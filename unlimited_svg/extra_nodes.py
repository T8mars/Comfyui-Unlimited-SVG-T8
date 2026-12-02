"""Native SVG conversion, preview and export nodes."""

from io import BytesIO
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import folder_paths
from comfy_api.latest import io, ui

from .animation import animate_from_frames, write_animation
from .live_preview import generation_result
from .svg_utils import extract_and_repair_svg, rasterize_svg, sanitize_svg

CATEGORY = "svg/unlimited_svg"


def svg_at(svg, index=0):
    if not 0 <= index < len(svg.data):
        raise ValueError(f"SVG batch has {len(svg.data)} entries, index {index} is unavailable")
    return svg.data[index].getvalue().decode("utf-8")


def svg_io(text):
    return io.SVG.Type([BytesIO(text.encode("utf-8"))])


def write_output(prefix, suffix, data):
    output = Path(folder_paths.get_output_directory())
    directory, name, counter, _, _ = folder_paths.get_save_image_path(prefix, str(output))
    if not Path(directory).resolve().is_relative_to(output.resolve()):
        raise ValueError("Export must stay within the configured ComfyUI output directory")
    while True:
        target = Path(directory) / f"{name}_{counter:05}_{suffix}"
        try:
            stream = target.open("xb")
        except FileExistsError:
            counter += 1
            continue
        try:
            with stream as opened:
                opened.write(data)
        except OSError:
            target.unlink(missing_ok=True)
            raise
        return target.relative_to(output).as_posix()


class UnlimitedSVGToString(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGToString", display_name="SVG to String", category=CATEGORY,
                         inputs=[io.SVG.Input("svg"), io.Int.Input("index", default=0, min=0, max=4096)],
                         outputs=[io.String.Output(display_name="svg_text")])

    @classmethod
    def execute(cls, svg, index):
        return io.NodeOutput(svg_at(svg, index))


class UnlimitedSVGFromString(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGFromString", display_name="String to SVG", category=CATEGORY,
                         inputs=[io.String.Input("text", multiline=True), io.Boolean.Input("repair", default=False)],
                         outputs=[io.SVG.Output(), io.Boolean.Output(display_name="repaired")])

    @classmethod
    def execute(cls, text, repair):
        svg, changed = extract_and_repair_svg(text, repair)
        return io.NodeOutput(svg_io(svg), changed)


class UnlimitedSVGPreview(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGPreview", display_name="Preview SVG", category=CATEGORY,
                         is_output_node=True, inputs=[io.SVG.Input("svg"), io.Int.Input("index", default=0, min=0, max=4096)],
                         outputs=[io.SVG.Output(), io.Image.Output(display_name="preview")])

    @classmethod
    def execute(cls, svg, index):
        preview, _ = rasterize_svg(svg_at(svg, index), long_edge=768)
        return io.NodeOutput(svg, preview, ui=ui.PreviewImage(preview))


class UnlimitedSVGSavePlain(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGSavePlain", display_name="Save Plain SVG", category=CATEGORY,
                         is_output_node=True, inputs=[io.SVG.Input("svg"),
                             io.String.Input("filename_prefix", default="UnlimitedSVG/image"),
                             io.String.Input("raw_text", default="", multiline=True, optional=True),
                             io.String.Input("generation_stats", default="", optional=True, advanced=True)],
                         outputs=[io.String.Output(display_name="paths_json")])

    @classmethod
    def execute(cls, svg, filename_prefix, raw_text="", generation_stats=""):
        history = {}
        if generation_stats:
            try:
                decoded = json.loads(generation_stats)
                records = decoded if isinstance(decoded, list) else [decoded]
                history["unlimited_svg_result"] = [generation_result(record) for record in records]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError("Connect generation_stats to Image to SVG's stats_json output.") from exc
        content = [sanitize_svg(svg_at(svg, index)).encode("utf-8") for index in range(len(svg.data))]
        paths = [write_output(filename_prefix, ".svg", item) for item in content]
        if raw_text:
            paths.append(write_output(filename_prefix, ".txt", raw_text.encode("utf-8")))
        history["unlimited_svg_files"] = paths
        return io.NodeOutput(json.dumps(paths, ensure_ascii=False), ui=history)


class UnlimitedSVGAnimate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGAnimate", display_name="Animate SVG from Video", category=CATEGORY,
                         inputs=[io.SVG.Input("svg"), io.Image.Input("frames"),
                             io.Float.Input("fps", default=16, min=1, max=60),
                             io.Combo.Input("loop", options=["loop", "pingpong"], default="loop")],
                         outputs=[io.SVG.Output(display_name="static_svg"), io.String.Output(display_name="animated_svg"),
                                  io.Image.Output(display_name="preview_frames")])

    @classmethod
    def execute(cls, svg, frames, fps, loop):
        text, preview = animate_from_frames(svg_at(svg), frames, fps, loop == "pingpong")
        return io.NodeOutput(svg, text, preview)


class UnlimitedSVGSaveAnimation(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="UnlimitedSVGSaveAnimation", display_name="Save SVG Animation", category=CATEGORY,
                         is_output_node=True, inputs=[io.Image.Input("frames"),
                             io.Combo.Input("format", options=["gif", "webm"], default="gif"),
                             io.Float.Input("fps", default=16, min=1, max=60),
                             io.String.Input("filename_prefix", default="UnlimitedSVG/motion"),
                             io.String.Input("animated_svg", default="", optional=True)],
                         outputs=[io.String.Output(display_name="paths_json")])

    @classmethod
    def execute(cls, frames, format, fps, filename_prefix, animated_svg=""):
        motion = None
        if animated_svg.strip():
            # Admit only the subset of transform values generated by the animation node.
            safe_root = ET.fromstring(sanitize_svg(animated_svg))
            source = ET.fromstring(animated_svg)
            groups = {element.attrib["id"]: element for element in safe_root.iter() if "id" in element.attrib}
            from .animation import copy_motion_tag

            for src in source.iter():
                dst = groups.get(src.get("id"))
                if dst is None:
                    continue
                for child in src:
                    copy_motion_tag(child, dst)
            motion = ET.tostring(safe_root, encoding="utf-8")
        paths = [write_output(filename_prefix, "." + format, write_animation(frames, fps, format))]
        if motion is not None:
            paths.append(write_output(filename_prefix, ".svg", motion))
        return io.NodeOutput(json.dumps(paths, ensure_ascii=False))
