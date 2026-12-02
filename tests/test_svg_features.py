"""Regression coverage for local SVG exports and region masking."""

from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
import zipfile

import numpy as np
from PIL import Image, ImageSequence
from safetensors.torch import save_file
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unlimited_svg.animation import animate_from_frames, write_animation
from unlimited_svg.extra_nodes import UnlimitedSVGPreview, UnlimitedSVGSaveAnimation, UnlimitedSVGSavePlain, write_output
from unlimited_svg.loader import checkpoint_cache_fingerprint, list_unlimited_svg_models
from unlimited_svg.nodes import UnlimitedSVGGenerate, UnlimitedSVGRasterize, UnlimitedSVGRegionTrace
from unlimited_svg.routes import _image_png, _render_export, _transparent_png
from unlimited_svg.svg_utils import (clip_svg_to_mask, composite_region_svgs, extract_and_repair_svg, rasterize_svg,
                                     sanitize_svg, tensor_to_pil_rgb_flat, unpad_and_clean_svg)

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect x="12" y="16" width="24" height="24" fill="red"/></svg>'


class SVGFeatureTests(unittest.TestCase):
    def test_mask_retains_thin_lines_pixels_and_holes(self):
        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8"/></svg>'
        empty = torch.zeros((8, 8))
        line = empty.clone()
        line[2, 1:6] = 1
        ring = empty.clone()
        ring[1:7, 1:7] = 1
        ring[3:5, 3:5] = 0
        for mask in (empty, line, ring):
            _, rendered = rasterize_svg(clip_svg_to_mask(svg, mask), 8, 8, "transparent")
            torch.testing.assert_close((rendered[0] < 0.5).float(), mask)

    def test_composite_rewrites_quoted_gradient_references(self):
        svg = ('<svg viewBox="0 0 10 10"><defs><linearGradient id="paint">'
               '<stop offset="0" stop-color="red"/><stop offset="1" stop-color="red"/>'
               '</linearGradient></defs><rect width="10" height="10" fill="url( \'#paint\' )"/></svg>')
        master = composite_region_svgs(20, 10, [(0, 0, 10, 10, svg, "left"), (10, 0, 10, 10, svg, "right")])
        self.assertIn('fill="url(#r0_paint)"', master)
        self.assertIn('fill="url(#r1_paint)"', master)
        rendered, _ = rasterize_svg(master, 20, 10)
        for column in (5, 15):
            torch.testing.assert_close(rendered[0, 5, column], torch.tensor([1.0, 0, 0]))

    def test_composite_and_cleanup_preserve_inherited_color_and_alpha(self):
        path = '<path d="M 0 0 H 10 V 10 H 0 Z" fill="#f00"/>'
        svg = ('<svg viewBox="0 0 10 10" fill="#f00" fill-opacity=".5">'
               '<rect width="10" height="10"/>' + path + '</svg>')
        expected, expected_alpha = rasterize_svg(svg, 10, 10, "transparent")
        master = composite_region_svgs(10, 10, [(0, 0, 10, 10, svg, "region")])
        rendered, mask = rasterize_svg(master, 10, 10, "transparent")
        torch.testing.assert_close(rendered, expected)
        torch.testing.assert_close(mask, expected_alpha)
        layered = svg.replace(path, path * 2)
        _, original_mask = rasterize_svg(layered, 10, 10)
        _, cleaned_mask = rasterize_svg(unpad_and_clean_svg(layered), 10, 10)
        torch.testing.assert_close(cleaned_mask, original_mask)

    def test_cleanup_rounds_adjacent_path_numbers_without_merging_arc_flags(self):
        text = '<svg><path d="M0-0.001L10.123.04 A5 5 0 0110.123 20.123 Z"/></svg>'
        root = ET.fromstring(unpad_and_clean_svg(text))
        self.assertEqual(root[0].get("d"), "M 0 0 L 10.12 .04 A 5 5 0 0 1 10.12 20.12 Z")

    def test_preprocessing_multiplies_rgba_alpha_with_additional_mask(self):
        image = torch.tensor([[[1.0, 0.0, 0.0, 0.5], [1.0, 0.0, 0.0, 0.0]]])
        result = tensor_to_pil_rgb_flat(image, torch.tensor([[0.5, 0.0]]))
        self.assertEqual(result.getpixel((0, 0)), (255, 191, 191))
        self.assertEqual(result.getpixel((1, 0)), (255, 255, 255))

    def test_malformed_or_batched_continuation_fails_before_encoding(self):
        with patch("unlimited_svg.nodes._encode_batch") as encode:
            with self.assertRaisesRegex(ValueError, "Invalid continuation"):
                UnlimitedSVGGenerate.execute(None, image=torch.zeros((1, 2, 2, 3)), continuation="{")
            with self.assertRaisesRegex(ValueError, "one image"):
                UnlimitedSVGGenerate.execute(None, image=torch.zeros((2, 2, 2, 3)),
                                             continuation='{"identity":{},"text":"<svg"}')
            encode.assert_not_called()

    def test_empty_svg_connection_requires_explicit_content(self):
        empty = SimpleNamespace(data=[])
        with self.assertRaisesRegex(ValueError, "usable SVG"):
            UnlimitedSVGRasterize.execute(empty)
        result = UnlimitedSVGRasterize.execute(empty, '<svg viewBox="0 0 8 8"/>', width=64)
        self.assertEqual(tuple(result.result[0].shape), (1, 64, 64, 3))

    def test_odd_webm_size_and_failed_batch_file_name(self):
        import av

        video = _render_export([[SVG, SVG]], 65, 12, "webm", False, [], Event())
        with av.open(BytesIO(video)) as media:
            self.assertEqual([(frame.width, frame.height) for frame in media.decode(video=0)], [(65, 65)] * 2)
        with self.assertRaisesRegex(ValueError, r"broken-drawing \(item 2\)"):
            _render_export([[SVG], ["<svg"]], 65, 12, "gif", True, ["first", "broken-drawing"], Event())

    def test_cache_fingerprint_updates_when_model_or_sidecar_is_replaced(self):
        with TemporaryDirectory() as cache:
            checkpoint = Path(cache) / "model.safetensors"
            checkpoint.write_bytes(b"first revision")
            with patch("unlimited_svg.loader.resolve_model_path", return_value=str(checkpoint)):
                original = checkpoint_cache_fingerprint("model")
                self.assertEqual(original, checkpoint_cache_fingerprint("model"))
                checkpoint.write_bytes(b"second revision with other weights")
                modified = checkpoint_cache_fingerprint("model")
                self.assertNotEqual(original, modified)
                (Path(cache) / "tokenizer.json").write_text("{}", encoding="utf-8")
                self.assertNotEqual(modified, checkpoint_cache_fingerprint("model"))
    def test_workbench_normalizes_animated_and_rotated_images(self):
        frame = Image.new("RGB", (12, 8), "red")
        gif = BytesIO()
        frame.save(gif, "GIF", save_all=True, append_images=[Image.new("RGB", frame.size, "blue")])
        png, animated = _image_png(gif.getvalue(), None)
        with Image.open(BytesIO(png)) as normalized:
            self.assertTrue(animated)
            self.assertEqual(normalized.mode, "RGB")
            self.assertEqual(normalized.getpixel((0, 0)), (255, 0, 0))
        exif = frame.getexif()
        exif[274] = 6
        jpeg = BytesIO()
        frame.save(jpeg, "JPEG", exif=exif)
        png, animated = _image_png(jpeg.getvalue(), None)
        with Image.open(BytesIO(png)) as normalized:
            self.assertFalse(animated)
            self.assertEqual(normalized.size, (8, 12))
        source = BytesIO()
        Image.new("RGBA", frame.size, (255, 0, 0, 127)).save(source, "PNG")
        png, _ = _image_png(source.getvalue(), None)
        with Image.open(BytesIO(png)) as normalized:
            self.assertEqual(normalized.getpixel((0, 0)), (255, 0, 0, 127))

    def test_raster_uses_viewport_dimensions_and_standard_units(self):
        different = SVG.replace('viewBox="0 0 64 64"', 'width="100" height="100" viewBox="0 0 1 10"')
        with Image.open(BytesIO(_transparent_png(different, 160))) as image:
            self.assertEqual(image.size, (160, 160))
        physical = SVG.replace('viewBox="0 0 64 64"', 'width="1mm" height="2cm"')
        with Image.open(BytesIO(_transparent_png(physical, 160))) as image:
            self.assertEqual(image.size, (8, 160))
        one_dimension = '<svg width="100"><rect width="100" height="150"/></svg>'
        with Image.open(BytesIO(_transparent_png(one_dimension, 150))) as image:
            self.assertEqual(image.size, (100, 150))
        tiny = SVG.replace('0 0 64 64', '0 0 1e-309 2e-309')
        with self.assertRaisesRegex(ValueError, "dimensions"):
            _transparent_png(tiny, 160)

    def test_preview_fits_the_long_edge_for_extreme_portrait_svg(self):
        markup = b'<svg viewBox="0 0 1 1000"><rect width="1" height="1000"/></svg>'
        svg = SimpleNamespace(data=[BytesIO(markup)])
        with patch("unlimited_svg.extra_nodes.ui.PreviewImage"):
            result = UnlimitedSVGPreview.execute(svg, 0)
        self.assertEqual(tuple(result.result[1].shape), (1, 768, 1, 3))

    def test_invalid_animated_svg_writes_no_media(self):
        with patch("unlimited_svg.extra_nodes.write_output") as write:
            with self.assertRaises(ET.ParseError):
                UnlimitedSVGSaveAnimation.execute(torch.zeros((2, 4, 4, 3)), "gif", 12, "fixture", "<svg")
            write.assert_not_called()

    def test_failed_export_removes_only_its_partial_output(self):
        with TemporaryDirectory() as directory:
            existing = Path(directory) / "drawing_00001_.svg"
            existing.write_bytes(b"existing")
            original_open = Path.open

            @contextmanager
            def failing_stream(path, mode):
                with original_open(path, mode) as stream:
                    def write(data):
                        stream.write(data[:2])
                        raise OSError("disk full")

                    yield SimpleNamespace(write=write)

            def open_file(path, mode):
                return original_open(path, mode) if path == existing else failing_stream(path, mode)

            with (patch("unlimited_svg.extra_nodes.folder_paths.get_output_directory", return_value=directory),
                  patch("unlimited_svg.extra_nodes.folder_paths.get_save_image_path", return_value=(directory, "drawing", 1, "", "drawing")),
                  patch.object(Path, "open", open_file)):
                with self.assertRaisesRegex(OSError, "disk full"):
                    write_output("drawing", ".svg", b"test export")
            self.assertEqual(list(Path(directory).iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), b"existing")

    def test_save_node_carries_result_even_when_generation_is_cached(self):
        svg = SimpleNamespace(data=[BytesIO(SVG.encode())])
        continuation = {"text": "<svg"}
        stats = {"status": "max_tokens", "svg": SVG, "raw_text": "<svg", "was_repaired": True,
                 "diagnostic": "", "continuation": continuation, "segments": [{"generated_tokens": 100}]}
        with patch("unlimited_svg.extra_nodes.write_output", return_value="Studio.svg"):
            result = UnlimitedSVGSavePlain.execute(svg, "Studio", generation_stats=json.dumps(stats))
        self.assertEqual(result.ui["unlimited_svg_files"], ["Studio.svg"])
        self.assertEqual(result.ui["unlimited_svg_result"][0]["continuation"], continuation)
        self.assertEqual(result.ui["unlimited_svg_result"][0]["tokens"], 100)

    def test_invalid_item_in_batch_writes_no_svg_files(self):
        svg = SimpleNamespace(data=[BytesIO(SVG.encode()), BytesIO(b"<svg")])
        with patch("unlimited_svg.extra_nodes.write_output") as write:
            with self.assertRaises(ET.ParseError):
                UnlimitedSVGSavePlain.execute(svg, "Studio")
            write.assert_not_called()

    def test_high_rate_gif_uses_cumulative_frame_time(self):
        frames = torch.zeros((6, 8, 8, 3))
        for number, frame in enumerate(frames):
            frame[:, number, :].fill_(1)
        with Image.open(BytesIO(write_animation(frames, 60, "gif"))) as gif:
            self.assertEqual(gif.n_frames, 6)
            self.assertEqual(sum(frame.info["duration"] for frame in ImageSequence.Iterator(gif)), 100)

    def test_saving_one_frame_supports_gif_and_webm(self):
        import av

        still = torch.zeros((1, 8, 8, 3))
        with Image.open(BytesIO(write_animation(still, 12, "gif"))) as gif:
            self.assertEqual(gif.n_frames, 1)
        with av.open(BytesIO(write_animation(still, 12, "webm"))) as webm:
            self.assertEqual(len(list(webm.decode(video=0))), 1)
        with self.assertRaisesRegex(ValueError, "between 2 and"):
            animate_from_frames(SVG, still, 12)

    def test_region_trace_combines_region_mask_with_source_alpha(self):
        rgba = torch.ones((1, 2, 3, 4))
        rgba[0, 0, :, 3] = torch.tensor([0.0, 0.25, 0.5])
        mask = torch.tensor([[1.0, 1.0, 0.5], [1.0, 0.5, 0.25]])
        with patch("unlimited_svg.nodes._encode_single_image", side_effect=RuntimeError("capture crop")) as encode:
            with self.assertRaisesRegex(RuntimeError, "capture crop"):
                UnlimitedSVGRegionTrace.execute(None, rgba, mask, crop_padding=16)
            expected = torch.tensor([[1.0, 0.75, 0.75], [0.0, 0.5, 0.75]])
            torch.testing.assert_close(encode.call_args.kwargs["mask"], expected)

    def test_replacing_index_shard_refreshes_models_and_selected_file_precedes_official(self):
        keys = ["model.sam_model.patch_embed.proj.weight", "model.vision_model.embeddings.class_embedding",
                "model.projector.layers.weight", "lm_head.weight", "model.embed_tokens.weight",
                "model.layers.0.self_attn.q_proj.weight"]
        header = {key: torch.zeros(1) for key in keys}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            shard = root / "model-00002-of-00003.SAFETENSORS"
            index = root / "Custom.SAFETENSORS.INDEX.JSON"
            index.write_text(json.dumps({"weight_map": dict.fromkeys(keys, shard.name)}), encoding="utf-8")
            shard.write_bytes(b"not a safetensors file")
            with (patch("unlimited_svg.loader.register_model_folders"),
                  patch("unlimited_svg.loader.folder_paths.get_folder_paths", return_value=[str(root)]),
                  patch("unlimited_svg.loader.folder_paths.get_filename_list", return_value=[]),
                  patch("unlimited_svg.loader._configured_model_files", return_value=[])):
                self.assertNotIn(index.name, list_unlimited_svg_models())
                save_file(header, shard)
                self.assertIn(index.name, list_unlimited_svg_models())
                preferred = root / "local-quant.safetensors"
                save_file(header, preferred)
                save_file(header, root / "model-00001-of-000001.safetensors")
                with patch("unlimited_svg.loader._configured_model_files", return_value=[preferred]):
                    self.assertEqual(list_unlimited_svg_models()[0], preferred.name)
                with TemporaryDirectory() as cache:
                    hub = Path(cache)
                    custom_name = "model-000-custom.safetensors"
                    save_file(header, hub / custom_name)
                    for name in ("models--baidu--Unlimited-SVG", "models--t8star--Unlimited-SVG-Comfy"):
                        snapshot = hub / name / "snapshots" / "rev1"
                        snapshot.mkdir(parents=True)
                        save_file(header, snapshot / "model.safetensors")
                    # Paths elsewhere remain invisible until ComfyUI registers the shared root.
                    self.assertNotIn("hf/rev1/model.safetensors", list_unlimited_svg_models())
                    with patch("unlimited_svg.loader.folder_paths.get_folder_paths", return_value=[str(hub)]):
                        labels = list_unlimited_svg_models()
                        self.assertIn("hf/rev1/model.safetensors", labels)
                        self.assertIn("hf/t8star/rev1/model.safetensors", labels)
                        self.assertIn(custom_name, labels)
                        self.assertFalse(any(label.startswith("models--") for label in labels))

    def test_workbench_png_and_single_clip_archive_preserve_geometry(self):
        import av

        wide = SVG.replace('0 0 64 64', '0 0 64 40')
        with Image.open(BytesIO(_transparent_png(wide, 64))) as image:
            self.assertEqual(image.size, (64, 40))
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(image.getpixel((0, 0))[3], 0)
            self.assertEqual(image.getpixel((20, 25))[3], 255)
        gif = _render_export([[wide, SVG]], 64, 12, "gif", True, ["single"], Event())
        with zipfile.ZipFile(BytesIO(gif)) as archive:
            self.assertEqual(archive.namelist(), ["single.gif"])
            with Image.open(BytesIO(archive.read("single.gif"))) as image:
                self.assertEqual(image.size, (64, 40))
        safe_names = _render_export([[wide], [wide], [wide]], 64, 12, "gif", True,
                                    ["CON.photo", "nul", "NUL"], Event())
        with zipfile.ZipFile(BytesIO(safe_names)) as archive:
            self.assertEqual(archive.namelist(), ["_CON.photo.gif", "_nul.gif", "_NUL-2.gif"])
        webm = _render_export([[wide, SVG]], 64, 12, "webm", False, [], Event())
        with av.open(BytesIO(webm)) as media:
            self.assertEqual([(frame.width, frame.height) for frame in media.decode(video=0)], [(64, 40)] * 2)

    def test_static_and_repaired_svg(self):
        with self.assertRaises(ValueError):
            extract_and_repair_svg("no vector drawing", True)
        repaired, changed = extract_and_repair_svg(SVG.removesuffix("</svg>") + '<path d="M 2', True)
        self.assertTrue(changed)
        self.assertEqual(len(list(ET.fromstring(repaired))), 1)
        markup = sanitize_svg('<svg xmlns="http://www.w3.org/2000/svg" onload="noop()"><script/><use href="#ok"/></svg>')
        self.assertNotIn("onload", markup)
        self.assertNotIn("script", markup)
        self.assertIn("#ok", markup)
        prefixed = '<svg:svg xmlns:svg="http://www.w3.org/2000/svg"><svg:rect/></svg:svg>'
        clean, repaired = extract_and_repair_svg(prefixed)
        self.assertFalse(repaired)
        self.assertEqual(ET.fromstring(clean)[0].tag, "{http://www.w3.org/2000/svg}rect")
        fenced, repaired = extract_and_repair_svg(f"```svg\n{prefixed}\n```", False)
        self.assertFalse(repaired)
        self.assertEqual(fenced, clean)
        partial, repaired = extract_and_repair_svg(prefixed.removesuffix("</svg:svg>"))
        self.assertTrue(repaired)
        self.assertEqual(partial, clean)

    def test_filter_keeps_definitions_and_only_the_matching_use_instances(self):
        svg = ('<svg viewBox="0 0 64 32"><defs><symbol id="shape"><rect width="8" height="8" fill="red"/></symbol>'
               '<g id="label"><text x="18" y="22">Hi</text></g><clipPath id="clip"><rect width="50" height="32"/>'
               '</clipPath></defs><use href="#shape"/><use href="#label" clip-path="url(#clip)"/></svg>')
        paths = unpad_and_clean_svg(svg, strip_gray_bg=False, element_filter="paths_only")
        text = unpad_and_clean_svg(svg, strip_gray_bg=False, element_filter="text_only")
        self.assertIn('href="#shape"', paths)
        self.assertNotIn('href="#label"', paths)
        self.assertIn('href="#label"', text)
        self.assertNotIn('href="#shape"', text)
        self.assertIn('<clipPath id="clip"><rect', text)
        for markup in (paths, text):
            _, mask = rasterize_svg(markup, 64, 32)
            self.assertGreater(torch.count_nonzero(mask < 1).item(), 0)

    def test_only_an_unclipped_canvas_covering_gray_background_is_removed(self):
        background = '<rect width="100" height="100" fill="#808080"/>'
        content = '<circle cx="40" cy="50" r="3"/>'
        svg = f'<svg viewBox="0 0 100 100">{background}{content}</svg>'
        self.assertNotIn('fill="#808080"', unpad_and_clean_svg(svg))
        shifted = svg.replace('<rect ', '<rect x="95" ')
        clipped = svg.replace('<rect ', '<rect clip-path="url(#clip)" ')
        for drawing in (shifted, clipped):
            self.assertIn('fill="#808080"', unpad_and_clean_svg(drawing))
        expanded = svg.replace('<rect width="100"', '<rect x="-1" width="101"')
        self.assertNotIn('fill="#808080"', unpad_and_clean_svg(expanded))

    def test_region_mask_keeps_interior(self):
        mask = torch.zeros((64, 64))
        mask[:, :24] = 1
        clipped = clip_svg_to_mask(SVG, mask)
        _, transparent = rasterize_svg(clipped, width=64, height=64)
        self.assertLess(float(transparent[0, 25, 20]), 0.1)
        self.assertGreater(float(transparent[0, 25, 30]), 0.9)

    def test_video_frames_to_smil_gif_and_webm(self):
        import av

        frames = torch.zeros((5, 64, 64, 3))
        for index, frame in enumerate(frames):
            frame[16:40, 12 + index * 2:36 + index * 2].fill_(1)
        animated, preview = animate_from_frames(SVG.replace("<rect ", '<rect id="motion_group_0" '), frames, 12, True)
        self.assertIn("animateTransform", animated)
        self.assertEqual(animated.count('id="motion_group_0"'), 1)
        self.assertIn('id="motion_group_1"', animated)
        self.assertEqual(len(preview), 8)
        self.assertTrue(write_animation(preview, 12, "gif").startswith(b"GIF"))
        webm = write_animation(preview, 12, "webm")
        with av.open(BytesIO(webm)) as media:
            self.assertEqual(len(list(media.decode(video=0))), len(preview))

    def test_motion_aligns_pixel_displacement_and_holds_final_svg_frame(self):
        frames = torch.zeros((2, 64, 128, 3))
        step = np.array([[1, 0, 20], [0, 1, 0]])
        for aspect in ("xMidYMid meet", "none"):
            svg = SVG.replace("viewBox=", f'preserveAspectRatio="{aspect}" viewBox=')
            with patch("unlimited_svg.animation._tracking_matrix", return_value=(step, None)):
                animated, preview = animate_from_frames(svg, frames, 2)
            root = ET.fromstring(animated)
            move = next(element for element in root.iter() if element.get("type") == "translate")
            self.assertEqual(move.get("values"), "0 0;20 0;20 0")
            self.assertEqual(float(move.get("dur")[:-1]), 1.0)
            torch.testing.assert_close(preview[0, 28, 80], torch.ones(3))
            torch.testing.assert_close(preview[1, 28, 80], torch.tensor([1., 0., 0.]))
            with patch("unlimited_svg.extra_nodes.write_output", return_value="file") as write:
                UnlimitedSVGSaveAnimation.execute(preview, "gif", 2, "fixture", animated)
            saved = ET.fromstring(write.call_args.args[2])
            saved_move = next(element for element in saved.iter() if element.get("type") == "translate")
            self.assertEqual(saved_move.get("values"), move.get("values"))

    def test_motion_rotation_crosses_180_degrees_without_a_reverse_spin(self):
        def affine(degrees):
            c, s = np.cos(np.deg2rad(degrees)), np.sin(np.deg2rad(degrees))
            return np.array([[c, -s, 0], [s, c, 0]])

        frames = torch.zeros((3, 64, 64, 3))
        with patch("unlimited_svg.animation._tracking_matrix", side_effect=[(affine(170), None), (affine(20), None)]):
            animated, _ = animate_from_frames(SVG, frames, 2)
        rotation = next(element for element in ET.fromstring(animated).iter() if element.get("type") == "rotate")
        self.assertEqual(rotation.get("values"), "0;170;190;190")


if __name__ == "__main__":
    unittest.main()
