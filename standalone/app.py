"""Loopback-only Unlimited-SVG application with direct local inference."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
import json
from pathlib import Path
import re
from secrets import compare_digest, token_urlsafe
from threading import Event
from urllib.parse import quote
from uuid import uuid4
import os

from aiohttp import web
from PIL import Image
import numpy as np
import torch
import folder_paths
import comfy.model_management as mm

from unlimited_svg.config import DEFAULT_PROMPT
from unlimited_svg.engine import INITIAL_KV_NEW_TOKENS, build_prompt_tokens, run_unlimited_svg_generation
from unlimited_svg.live_preview import LiveSVGStream
from unlimited_svg.loader import (MODEL_FILE_KEY, MODEL_FOLDER_KEY, checkpoint_cache_fingerprint,
                                  list_unlimited_svg_models, load_unlimited_svg_model, resolve_model_path)
from unlimited_svg.routes import _image_png, _transparent_png
from unlimited_svg.svg_utils import extract_and_repair_svg, prepare_image_for_deepencoder, sanitize_svg, unpad_and_clean_svg

ASSETS = Path(__file__).with_name("web")
PRESETS = {"logo": (0.0, 1.0), "illustration": (.45, .95), "photo": (.65, .95)}
MAX_IMAGE = 20 * 1024 * 1024
MAX_SVG = 4 * 1024 * 1024


def write_json(path, data):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass
class Job:
    image: bytes
    name: str
    model: str
    resolution: int
    preset: str
    limit: int
    raw: str = ""
    rng: str = ""
    phase: str = "loading"
    tokens: int = 0
    speed: float = 0
    svg: str = ""
    error: str = ""
    output: str = ""
    resumable: bool = False
    cancel: Event = field(default_factory=Event)


class PreviewSink:
    client_id = "standalone"

    def __init__(self, job, pad):
        self.job = job
        self.pad = pad
        self.prefix = job.raw

    def send_sync(self, _name, message, _client):
        if message["kind"] != "delta":
            return
        self.prefix += message["text"]
        self.job.tokens = message["tokens"]
        self.job.speed = message["tokens_per_second"]
        try:
            svg, _ = extract_and_repair_svg(self.prefix)
            self.job.svg = unpad_and_clean_svg(svg, pad_box=self.pad)
        except (ValueError, SyntaxError):
            return


class Studio:
    def __init__(self, root):
        self.root = root
        self.data = root / "data"
        self.output = self.data / "output"
        self.output.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data / "settings.json"
        self.settings = json.loads(self.settings_path.read_text(encoding="utf-8-sig")) if self.settings_path.is_file() else {}
        if not isinstance(self.settings, dict):
            raise ValueError(f"Invalid settings file: {self.settings_path}")
        self.model_home = root / "models" / MODEL_FOLDER_KEY
        self.model_home.mkdir(parents=True, exist_ok=True)
        folder_paths.models_dir = str(self.model_home.parent)
        self.model_warning = ""
        try:
            self.model_path = self.configure_models(self.settings.get("model_path", ""))
        except (OSError, ValueError) as exc:
            self.model_path = self.configure_models("")
            self.model_warning = str(exc)
        self.token = token_urlsafe(32)
        self.job = None
        self.task = None
        self.cached_model = None
        self.cached_fingerprint = None
        self.revision = 0

    def configure_models(self, value):
        if not isinstance(value, str):
            raise ValueError("请输入模型目录或权重文件路径。")
        target = Path(value).expanduser().resolve() if value else self.model_home
        if not target.exists():
            raise ValueError(f"模型路径不存在：{target}")
        if target.is_file() and not target.name.lower().endswith((".safetensors", ".safetensors.index.json")):
            raise ValueError("请选择 safetensors 权重或分片索引。")
        folder_paths.folder_names_and_paths[MODEL_FOLDER_KEY] = ([str(target.parent if target.is_file() else target)], {".safetensors"})
        folder_paths.folder_names_and_paths[MODEL_FILE_KEY] = ([str(target)] if target.is_file() else [], set())
        return target

    def require_idle(self):
        if self.task is not None and not self.task.done():
            raise ValueError("请等待当前任务结束，或先停止。")

    def set_preferences(self, value, auto_update):
        self.require_idle()
        if not isinstance(value, str):
            raise ValueError("请输入模型目录或权重文件路径。")
        self.model_path = self.configure_models(value.strip())
        self.settings.update(model_path=str(self.model_path), auto_update=bool(auto_update))
        write_json(self.settings_path, self.settings)
        self.model_warning = ""

    def model_info(self):
        choices = list_unlimited_svg_models()
        default = choices[0] if self.model_path.is_file() and choices else next(
            (item for item in choices if "w4a8" in item.lower()), choices[0] if choices else "")
        return {"models": choices, "modelPath": str(self.model_path), "defaultModel": default,
                "autoUpdate": self.settings.get("auto_update", True), "outputDirectory": str(self.output),
                "modelWarning": self.model_warning}

    def start(self, image, name, model, resolution, preset, limit, previous=None):
        self.require_idle()
        if resolution not in {1024, 1280, 1536, 2048} or preset not in PRESETS or not 1 <= limit <= 30000:
            raise ValueError("请检查分辨率、预设和生成上限。")
        if not model:
            raise ValueError("请先选择模型权重。")
        self.job = Job(image, name, model, resolution, preset, limit, raw=previous.raw if previous else "",
                       rng=previous.rng if previous else "")
        self.revision += 1
        self.task = asyncio.create_task(asyncio.to_thread(self.run, self.job))

    def run(self, job):
        mm.interrupt_current_processing(False)
        try:
            png, _ = _image_png(job.image, None)
            with Image.open(BytesIO(png)) as image:
                tensor = torch.from_numpy(np.array(image.convert("RGBA"))).float() / 255
            fingerprint = checkpoint_cache_fingerprint(job.model)
            if fingerprint != self.cached_fingerprint:
                self.cached_model = None
                self.cached_fingerprint = None
                handle = load_unlimited_svg_model(resolve_model_path(job.model))
                self.cached_model, self.cached_fingerprint = handle, fingerprint
            else:
                handle = self.cached_model
            if job.cancel.is_set():
                job.phase = "stopped"
                return
            job.phase = "encoding"
            with torch.inference_mode():
                pixels, pad = prepare_image_for_deepencoder(tensor, target_size=job.resolution)
                device = handle.load_vision(job.resolution)
                vision = handle.vision.encode_image(pixels.to(device=device, dtype=handle.compute_dtype), use_triton=True).cpu()
                if job.cancel.is_set():
                    job.phase = "stopped"
                    return
                count = len(build_prompt_tokens(handle.tokenizer, handle.config, vision.shape[1])[0])
                count += len(handle.tokenizer.encode(job.raw, add_special_tokens=False)) if job.raw else 0
                device = handle.load_decoder(count + job.limit)
                if job.cancel.is_set():
                    job.phase = "stopped"
                    return
                job.phase = "generating"
                sink = PreviewSink(job, pad)
                live = LiveSVGStream(handle.tokenizer, "studio", server=sink, min_interval=.45)
                live.start(prefix=job.raw)
                temperature, top_p = PRESETS[job.preset]
                job.raw, stats = run_unlimited_svg_generation(
                    model=handle.model, tokenizer=handle.tokenizer,
                    vision_embeds=vision.to(device=device, dtype=handle.compute_dtype), prompt=DEFAULT_PROMPT,
                    max_new_tokens=job.limit, temperature=temperature, top_p=top_p,
                    kv_dtype=handle.resolved_kv_dtype(), use_triton_moe=handle._use_triton_moe(),
                    speculative_mode="auto_svg_ngram_trie", use_cuda_graph=True, anti_loop_guard=False, prefix=job.raw, rng_state=job.rng,
                    static_weights=handle.decoder_weights_static(), dynamic_vram=handle.decoder_patcher.is_dynamic(),
                    pin_decoder=handle.decoder_fits_vram(count + min(job.limit, INITIAL_KV_NEW_TOKENS)),
                    free_memory=handle.free_memory_for, token_callback=live, keep_partial_on_cancel=True,
                )
            job.tokens, job.speed, job.rng = stats.generated_tokens, round(stats.tokens_per_second, 1), stats.rng_state
            job.resumable = bool(job.raw and stats.stopped_reason in {"max_tokens", "cancelled", "out_of_memory"})
            if job.raw:
                try:
                    svg, _ = extract_and_repair_svg(job.raw)
                    job.svg = unpad_and_clean_svg(svg, pad_box=pad)
                    job.output = str(self.save_output(job.name, ".svg", job.svg.encode("utf-8")))
                except (ValueError, SyntaxError):
                    job.error = "本次未生成可用的 SVG。可下载原始文本。"
                    job.output = str(self.save_output(job.name, ".svg.txt", job.raw.encode("utf-8")))
            job.phase = "stopped" if job.cancel.is_set() else "done"
        except Exception as exc:
            job.error = str(exc)
            job.phase = "stopped" if job.cancel.is_set() else "error"
        finally:
            mm.interrupt_current_processing(False)

    def save_output(self, name, extension, data):
        label = re.sub(r"[^\w.-]", "_", Path(name).stem).strip("._")[:64] or "drawing"
        path = self.output / f"{label}_{datetime.now():%Y%m%d-%H%M%S}_{uuid4().hex[:6]}{extension}"
        with path.open("xb") as stream:
            stream.write(data)
        return path

    def state(self):
        job = self.job
        if not job:
            return {"phase": "idle", "revision": self.revision}
        phase = "stopping" if job.cancel.is_set() and self.task and not self.task.done() else job.phase
        return {"phase": phase, "revision": self.revision, "tokens": job.tokens, "speed": job.speed,
                "svg": job.svg, "hasRaw": bool(job.raw), "error": job.error, "output": job.output,
                "resumable": job.resumable}


def make_app(studio):
    @web.middleware
    async def guard(request, handler):
        if request.path.startswith("/api/") and not compare_digest(request.headers.get("X-USVG-Token", ""), studio.token):
            return web.json_response({"error": "请重新打开当前本地页面。"}, status=403)
        try:
            response = await handler(request)
        except (OSError, TypeError, ValueError, RuntimeError, SyntaxError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def index(_request):
        return web.Response(text=(ASSETS / "index.html").read_text(encoding="utf-8").replace("{{TOKEN}}", studio.token), content_type="text/html")

    async def models(_request):
        return web.json_response(await asyncio.to_thread(studio.model_info))

    async def preferences(request):
        settings = await request.json()
        studio.set_preferences(settings.get("path", ""), settings.get("autoUpdate", True))
        return await models(request)

    async def generate(request):
        studio.require_idle()
        form = await request.post()
        item = form.get("image")
        if not isinstance(item, web.FileField):
            raise ValueError("请先打开一张图片。")
        image = item.file.read(MAX_IMAGE + 1)
        if not image or len(image) > MAX_IMAGE:
            raise ValueError("图片大小须在 20 MiB 以内。")
        studio.start(image, item.filename, form.get("model"), int(form.get("resolution")), form.get("preset"), int(form.get("limit")))
        return web.json_response(studio.state())

    async def resume(request):
        previous = studio.job
        if not previous or not previous.resumable:
            raise ValueError("当前任务没有可继续生成的内容。")
        limit = int((await request.json()).get("limit"))
        studio.start(previous.image, previous.name, previous.model, previous.resolution, previous.preset, limit, previous)
        return web.json_response(studio.state())

    async def stop(_request):
        if studio.job and studio.task and not studio.task.done():
            studio.job.cancel.set()
            mm.interrupt_current_processing(True)
        return web.json_response(studio.state())

    async def state(_request):
        return web.json_response(studio.state())

    async def save(request):
        studio.require_idle()
        body = await request.json()
        markup = body.get("svg", "")
        if not isinstance(markup, str) or len(markup.encode("utf-8")) > MAX_SVG:
            raise ValueError("SVG 源码须在 4 MiB 以内。")
        safe = sanitize_svg(markup)
        if body.get("format") == "png":
            width = int(body.get("width", 1024))
            if not 64 <= width <= 4096:
                raise ValueError("PNG 最长边应在 64 至 4096 像素之间。")
            data = await asyncio.to_thread(_transparent_png, safe, width)
            suffix, mime = ".png", "image/png"
        else:
            data, suffix, mime = safe.encode("utf-8"), ".svg", "image/svg+xml"
        name = studio.job.name if studio.job else body.get("name", "drawing")
        output = studio.save_output(name, suffix, data)
        return web.Response(body=data, content_type=mime, headers={"X-USVG-Filename": quote(output.name), "X-USVG-Path": quote(str(output))})

    async def raw(_request):
        if not studio.job or not studio.job.raw:
            raise ValueError("没有可下载的原始生成文本。")
        return web.Response(text=studio.job.raw)

    async def output(_request):
        if os.name == "nt":
            os.startfile(studio.output)
        return web.json_response({"path": str(studio.output)})

    app = web.Application(middlewares=[guard], client_max_size=MAX_IMAGE + 1024 * 1024)
    app.add_routes([web.get("/", index), web.get("/api/models", models), web.post("/api/settings", preferences),
                    web.get("/api/state", state), web.post("/api/generate", generate), web.post("/api/resume", resume),
                    web.post("/api/stop", stop), web.post("/api/save", save), web.get("/api/raw", raw),
                    web.post("/api/output", output), web.static("/assets", ASSETS)])
    return app


async def serve(root, ready, port):
    runner = web.AppRunner(make_app(Studio(root)))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    print(url, flush=True)
    if ready:
        write_json(ready, {"url": url})
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--ready", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    asyncio.run(serve(args.root.resolve(), args.ready, args.port))


if __name__ == "__main__":
    main()
