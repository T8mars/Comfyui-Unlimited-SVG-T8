"""Local ComfyUI routes used by the Unlimited-SVG workbench."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import re
from threading import Event
import zipfile

from aiohttp import web
import numpy as np
from PIL import Image, ImageOps
from xml.etree import ElementTree as ET
import torch

from .svg_utils import prepare_image_for_deepencoder, raster_size, rasterize_svg, sanitize_svg
from .animation import encode_gif, encode_webm


def _image_png(data, resolution):
    with Image.open(BytesIO(data)) as image:
        if image.format not in {"PNG", "JPEG", "WEBP", "GIF", "BMP"}:
            raise ValueError("Choose a PNG, JPEG, WebP, GIF or BMP image")
        if image.width * image.height > 32_000_000:
            raise ValueError("Image exceeds 32 megapixels")
        animated = getattr(image, "n_frames", 1) > 1
        rgba = ImageOps.exif_transpose(image).convert("RGBA")
    if resolution is None and rgba.getchannel("A").getextrema() == (255, 255):
        rgba = rgba.convert("RGB")
    if resolution is not None:
        img = torch.from_numpy(np.array(rgba)).float() / 255
        tensor, _ = prepare_image_for_deepencoder(img, target_size=resolution)
        preview = ((tensor[0].permute(1, 2, 0) + 1) * 127.5).round().byte().numpy()
        rgba = Image.fromarray(preview)
    buf = BytesIO()
    rgba.save(buf, "PNG")
    return buf.getvalue(), animated


async def _read_image(request, resolution):
    try:
        stream = await request.multipart()
        part = await stream.next()
        if part is None or part.name != "image":
            raise ValueError("Upload one image")
        data = bytearray()
        maximum = 20 if resolution is None else 128
        while chunk := await part.read_chunk():
            data.extend(chunk)
            if len(data) > maximum * 1024 * 1024:
                raise ValueError(f"Image exceeds {maximum} MiB")
        png, animated = await asyncio.to_thread(_image_png, data, resolution)
        upload_limit = getattr(request, "client_max_size", 0)
        if resolution is None and upload_limit and len(png) + 1024 > upload_limit:
            raise ValueError("The normalized PNG exceeds ComfyUI's upload limit. Reduce the image size or increase --max-upload-size.")
        return web.Response(body=png, content_type="image/png", headers={"X-Unlimited-SVG-Animated": str(int(animated))})
    except (OSError, ValueError, AssertionError, Image.DecompressionBombError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def normalize(request):
    return await _read_image(request, None)


async def prepare(request):
    resolution = request.query.get("resolution", "2048")
    if resolution not in {"1024", "1280", "1536", "2048"}:
        return web.json_response({"error": "Unsupported model input resolution"}, status=400)
    return await _read_image(request, int(resolution))


def _raster_frames(frames, width, format, cancelled):
    previous = None
    frame = None
    size = None
    for text in frames:
        if cancelled.is_set():
            return
        if text != previous:
            safe = sanitize_svg(text)
            w, h = raster_size(ET.fromstring(safe), width)
            raster, _ = rasterize_svg(safe, width=w, height=h)
            frame = Image.fromarray((raster[0].clamp(0, 1).numpy() * 255).round().astype(np.uint8))
            if size is None:
                size = frame.size
            elif frame.size != size:
                frame.thumbnail(size)
                canvas = Image.new("RGB", size, "white")
                canvas.paste(frame, ((canvas.width - frame.width) // 2, (canvas.height - frame.height) // 2))
                frame = canvas
            previous = text
        yield frame


def _render_animation(frames, width, fps, format, cancelled):
    rendered = _raster_frames(frames, width, format, cancelled)
    if format == "webm":
        content = encode_webm(map(np.asarray, rendered), fps)
        return None if cancelled.is_set() else content
    images = list(rendered)
    if cancelled.is_set():
        return None
    return encode_gif(images, fps)


def _render_export(cases, width, fps, format, archive_mode, names, cancelled):
    if not archive_mode:
        return _render_animation(cases[0], width, fps, format, cancelled)
    result = BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_STORED) as archive:
        used = set()
        for index, case in enumerate(cases, 1):
            stem = re.sub(r'[^\w\-. ]', "_", names[index - 1]).strip(". ")[:100] if index <= len(names) else ""
            base = stem or f"drawing-{index}"
            try:
                content = _render_animation(case, width, fps, format, cancelled)
            except (OSError, RuntimeError, SyntaxError, ValueError) as exc:
                raise ValueError(f"{base} (item {index}): {exc}") from exc
            if content is None:
                return None
            name = f"{base}.{format}"
            retry = 2
            while name.casefold() in used:
                name = f"{base}-{retry}.{format}"
                retry += 1
            used.add(name.casefold())
            archive.writestr(name, content)
    return result.getvalue()


async def export(request):
    try:
        if request.content_length is not None and request.content_length > 24 * 1024 * 1024:
            raise ValueError("Animation input exceeds 24 MiB")
        data = await request.json(loads=json.loads)
        if not isinstance(data, dict):
            raise ValueError("Expected export settings and SVG frames")
        cases = data["cases"]
        width, fps = data["width"], data["fps"]
        format = data.get("format", "gif")
        if type(width) is not int or type(fps) is not int or format not in {"gif", "webm"}:
            raise ValueError("Expected integer size and FPS, with GIF or WebM format")
        if not isinstance(cases, list) or any(not isinstance(case, list) or not all(isinstance(frame, str) for frame in case) for case in cases):
            raise ValueError("Expected lists of SVG text frames")
        if (not 64 <= width <= 1920 or not 1 <= fps <= 30 or not 1 <= len(cases) <= 12
                or sum(len(case) for case in cases) > 360 or any(not case for case in cases)):
            raise ValueError("Select 1–12 clips, at most 360 frames, a width of 64–1920 and 1–30 fps")
        if width * width * sum(len(case) for case in cases) > 120_000_000:
            raise ValueError("Export exceeds the pixel budget. Reduce width or clip duration.")
        names = data.get("names", [])
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("Expected export names as text")
        archive_mode = bool(data.get("archive")) or len(cases) > 1
        cancelled = Event()
        task = asyncio.create_task(asyncio.to_thread(_render_export, cases, width, fps, format, archive_mode, names, cancelled))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=.25)
                if request.transport is None or request.transport.is_closing():
                    cancelled.set()
            result = await task
        finally:
            cancelled.set()
        if result is None:
            return web.Response(status=499)
        mime = "application/zip" if archive_mode else {"gif": "image/gif", "webm": "video/webm"}[format]
        return web.Response(body=result, content_type=mime)
    except (KeyError, TypeError, ValueError, SyntaxError, RuntimeError, OSError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


def _transparent_png(text, width):
    safe = sanitize_svg(text)
    canvas_width, canvas_height = raster_size(ET.fromstring(safe), width)
    pixels, mask = rasterize_svg(safe, width=canvas_width, height=canvas_height, background="transparent")
    rgba = torch.cat((pixels[0], (1 - mask[0]).unsqueeze(-1)), dim=-1)
    output = BytesIO()
    Image.fromarray((rgba.clamp(0, 1).numpy() * 255).round().astype(np.uint8)).save(output, "PNG")
    return output.getvalue()


async def png(request):
    try:
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("svg"), str):
            raise ValueError("Expected SVG source and PNG size")
        width = data.get("width")
        if type(width) is not int or not 64 <= width <= 4096:
            raise ValueError("Choose a PNG long edge between 64 and 4096 pixels")
        return web.Response(body=await asyncio.to_thread(_transparent_png, data["svg"], width), content_type="image/png")
    except (SyntaxError, ValueError, RuntimeError, OSError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


def register():
    from server import PromptServer

    instance = getattr(PromptServer, "instance", None)
    if instance is not None:
        instance.routes.post("/unlimited_svg/prepare")(prepare)
        instance.routes.post("/unlimited_svg/normalize")(normalize)
        instance.routes.post("/unlimited_svg/gif")(export)
        instance.routes.post("/unlimited_svg/export")(export)
        instance.routes.post("/unlimited_svg/png")(png)
        instance.routes.get("/unlimited_svg/workflow")(workflow)
        instance.routes.get("/unlimited_svg/example-image")(example)


async def workflow(_request):
    source = Path(__file__).resolve().parents[1] / "workflows" / "01_basic_image_to_svg.json"
    return web.json_response(json.loads(source.read_text(encoding="utf-8")))


async def example(_request):
    return web.FileResponse(Path(__file__).resolve().parents[1] / "workflows" / "example.png")
