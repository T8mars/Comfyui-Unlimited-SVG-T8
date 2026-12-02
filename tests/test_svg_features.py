"""Regression coverage for local SVG exports and region masking."""

from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET
import zipfile

from PIL import Image, ImageSequence
from safetensors.torch import save_file
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unlimited_svg.animation import animate_from_frames, write_animation
from unlimited_svg.extra_nodes import UnlimitedSVGSaveAnimation, UnlimitedSVGSavePlain
from unlimited_svg.loader import checkpoint_cache_fingerprint, list_unlimited_svg_models
from unlimited_svg.nodes import UnlimitedSVGGenerate, UnlimitedSVGRasterize, UnlimitedSVGRegionTrace
from unlimited_svg.routes import _image_png, _render_export, _transparent_png
from unlimited_svg.svg_utils import clip_svg_to_mask, composite_region_svgs, extract_and_repair_svg, rasterize_svg, sanitize_svg, tensor_to_pil_rgb_flat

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
        tiny = SVG.replace('0 0 64 64', '0 0 1e-309 2e-309')
        with self.assertRaisesRegex(ValueError, "dimensions"):
            _transparent_png(tiny, 160)

    def test_invalid_animated_svg_writes_no_media(self):
        with patch("unlimited_svg.extra_nodes.write_output") as write:
            with self.assertRaises(ET.ParseError):
                UnlimitedSVGSaveAnimation.execute(torch.zeros((2, 4, 4, 3)), "gif", 12, "fixture", "<svg")
            write.assert_not_called()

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
                  patch.dict(os.environ, {"UNLIMITED_SVG_MODEL_DIR": str(root), "HF_HUB_CACHE": str(root / "hf")})):
                self.assertNotIn(index.name, list_unlimited_svg_models())
                save_file(header, shard)
                self.assertIn(index.name, list_unlimited_svg_models())
                preferred = root / "local-quant.safetensors"
                save_file(header, preferred)
                save_file(header, root / "model-00001-of-000001.safetensors")
                with patch.dict(os.environ, {"UNLIMITED_SVG_MODEL_DIR": str(preferred)}):
                    self.assertEqual(list_unlimited_svg_models()[0], preferred.name)
                with TemporaryDirectory() as cache:
                    hub = Path(cache)
                    snapshot = hub / "models--baidu--Unlimited-SVG" / "snapshots" / "rev1"
                    snapshot.mkdir(parents=True)
                    save_file(header, snapshot / "model.safetensors")
                    with patch.dict(os.environ, {"HF_HUB_CACHE": str(hub)}):
                        self.assertIn("hf/rev1/model.safetensors", list_unlimited_svg_models())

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


if __name__ == "__main__":
    unittest.main()
