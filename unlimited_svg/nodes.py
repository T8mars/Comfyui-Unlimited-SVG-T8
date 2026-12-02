"""ComfyUI V3 nodes for Unlimited-SVG."""

from __future__ import annotations

from io import BytesIO
import hashlib
import json
from typing import Optional

import torch

import comfy.model_management as mm
from comfy_api.latest import io

from .config import DEFAULT_PROMPT
from .engine import INITIAL_KV_NEW_TOKENS, build_prompt_tokens, run_unlimited_svg_generation
from .live_preview import LiveSVGStream, generation_result
from .loader import (
    UnlimitedSVGHandle,
    checkpoint_cache_fingerprint,
    list_unlimited_svg_models,
    load_unlimited_svg_model,
    register_model_folders,
    resolve_model_path,
)
from .svg_utils import (
    PadBox,
    clip_svg_to_mask,
    compare_raster_images,
    composite_region_svgs,
    count_svg_elements,
    extract_and_repair_svg,
    prepare_image_for_deepencoder,
    rasterize_svg,
    sanitize_svg,
    unpad_and_clean_svg,
)

register_model_folders()

UnlimitedSVGModelIO = io.Custom("UNLIMITED_SVG_MODEL")
SVGVisionEmbedsIO = io.Custom("SVG_VISION_EMBEDS")

_COMPUTE_DTYPES: dict[str, Optional[torch.dtype]] = {
    "auto": None,
    "bfloat16": torch.bfloat16,
    "float16": torch.float16,
    "float32": torch.float32,
}

_TASK_PRESETS: dict[str, tuple[float, float, int]] = {
    # (temperature, top_p, recommended_max_tokens_hint_unused)
    "custom": (-1.0, -1.0, 0),
    "technical_cad_chart (T=0.0)": (0.0, 1.0, 24576),
    "ui_icon_logo (T=0.1)": (0.1, 0.95, 16384),
    "illustration_anime (T=0.45)": (0.45, 0.95, 20480),
    "natural_photo_scene (T=0.65)": (0.65, 0.95, 24576),
}


def _svg_string_to_io(svg_text: str) -> io.SVG.Type:
    return io.SVG.Type([BytesIO(svg_text.encode("utf-8"))])


def _io_svg_to_string(svg_obj: io.SVG.Type) -> str:
    if not svg_obj.data:
        raise ValueError("The connected node did not produce a usable SVG.")
    buf = svg_obj.data[0]
    pos = buf.tell()
    buf.seek(0)
    raw = buf.read()
    buf.seek(pos)
    return raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _encode_single_image(
    handle: UnlimitedSVGHandle,
    image: torch.Tensor,
    resolution: int = 2048,
    use_triton: bool = True,
    mask: Optional[torch.Tensor] = None,
) -> dict:
    mm.throw_exception_if_processing_interrupted()
    img_t, pad_box = prepare_image_for_deepencoder(image, target_size=resolution, mask=mask)
    fingerprint = hashlib.sha256(img_t.numpy().tobytes()).hexdigest()
    device = handle.load_vision(resolution)
    vision_embeds = handle.vision.encode_image(
        img_t.to(device=device, dtype=handle.compute_dtype),
        use_triton=use_triton,
    )
    embeds = vision_embeds.to(mm.intermediate_device())
    return {"embeds": embeds, "pad_box": pad_box, "resolution": resolution,
            "fingerprint": fingerprint, "model": handle}


def _encode_batch(model, image, mask, resolution):
    if image.ndim == 3:
        image = image.unsqueeze(0)
    if image.ndim != 4 or min(image.shape[:3]) < 1 or image.shape[-1] not in (3, 4):
        raise ValueError("Connect a nonempty ComfyUI IMAGE with three or four channels")
    if mask is not None:
        if mask.ndim == 2:
            mask = mask.unsqueeze(0)
        if mask.ndim != 3 or len(mask) not in (1, len(image)):
            raise ValueError("Use one mask or one mask for each image")
    try:
        return [_encode_single_image(model, frame, resolution, mask=mask[0 if len(mask) == 1 else index] if mask is not None else None)
                for index, frame in enumerate(image)]
    except torch.OutOfMemoryError as exc:
        raise RuntimeError("GPU memory was exhausted while encoding the image. Try 1024 resolution or a smaller model.") from exc


def _parse_continuation(text):
    if not text.strip():
        return None
    try:
        state = json.loads(text)
        if (not isinstance(state, dict) or not isinstance(state.get("identity"), dict)
                or not isinstance(state.get("text"), str) or not isinstance(state.get("rng", ""), str)):
            raise ValueError
        return state
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid continuation. Reconnect the continuation output from this node or generate a fresh SVG.") from exc


def _decode_embeds(
    handle: UnlimitedSVGHandle,
    embeds: torch.Tensor,
    prompt: str,
    max_new_tokens: int,
    **gen_kwargs,
):
    """Load the decoder through ComfyUI with room for this run's KV cache, then generate.

    The whole-decoder pin (dynamic VRAM) is sized for the starting KV tier; the engine unpins
    mid-run if a later KV growth needs the room.
    """
    num_vis = int(embeds.shape[1])
    prompt_len = len(build_prompt_tokens(handle.tokenizer, handle.config, num_vis, prompt=prompt)[0])
    if gen_kwargs.get("prefix"):
        prompt_len += len(handle.tokenizer.encode(gen_kwargs["prefix"], add_special_tokens=False))
    total_tokens = prompt_len + max_new_tokens
    device = handle.load_decoder(total_tokens)
    return run_unlimited_svg_generation(
        model=handle.model,
        tokenizer=handle.tokenizer,
        vision_embeds=embeds.to(device=device, dtype=handle.compute_dtype),
        prompt=prompt,
        max_new_tokens=max_new_tokens,
        kv_dtype=handle.resolved_kv_dtype(),
        use_triton_moe=handle._use_triton_moe(),
        static_weights=handle.decoder_weights_static(),
        dynamic_vram=handle.decoder_patcher.is_dynamic(),
        pin_decoder=handle.decoder_fits_vram(prompt_len + min(max_new_tokens, INITIAL_KV_NEW_TOKENS)),
        free_memory=handle.free_memory_for,
        **gen_kwargs,
    )


class SVGTextGeneration:
    """The core Generate Text protocol backed by the same managed vision/decoder handle."""

    def __init__(self, handle):
        self.handle = handle

    def tokenize(self, text, image=None, images=None, **extras):
        supplied = list(images or [])
        if image is not None:
            supplied.insert(0, image)
        if len(supplied) != 1 or supplied[0].shape[0] != 1 or any(extras.get(k) for k in ("videos", "audios")):
            raise ValueError("Unlimited-SVG Generate Text expects one image")
        return [(text or DEFAULT_PROMPT, supplied[0]), []]

    def generate(self, tokens, max_length, do_sample=False, temperature=1.0, top_k=0, top_p=1.0,
                 min_p=0.0, repetition_penalty=1.0, presence_penalty=0.0, seed=None, **_):
        prompt, image = tokens[0]
        encoded = _encode_single_image(self.handle, image)
        text, _ = _decode_embeds(self.handle, encoded["embeds"], prompt, max_length,
                                 temperature=temperature if do_sample else 0.0, top_k=top_k, top_p=top_p,
                                 min_p=min_p, repetition_penalty=repetition_penalty,
                                 presence_penalty=presence_penalty, seed=seed or 0)
        return text

    def decode(self, ids, **_):
        return ids if isinstance(ids, str) else self.handle.tokenizer.decode(ids)


class UnlimitedSVGLoader(io.ComfyNode):
    @classmethod
    def fingerprint_inputs(cls, model_name, **_):
        return checkpoint_cache_fingerprint(model_name)

    @classmethod
    def define_schema(cls):
        models = list_unlimited_svg_models()
        return io.Schema(
            node_id="UnlimitedSVGLoader",
            display_name="Load Unlimited-SVG Model",
            category="loaders/svg",
            description="Load a single-file native Unlimited-SVG checkpoint (Hybrid W4A8, Quality W6A8, INT8 ConvRot, or BF16) or raw baidu/Unlimited-SVG safetensors.",
            inputs=[
                io.Combo.Input(
                    "model_name",
                    options=models or ["(place .safetensors in models/unlimited_svg/)"],
                    default=models[0] if models else None,
                    tooltip="Unlimited-SVG .safetensors checkpoint in models/unlimited_svg/ (or models/text_encoders/).",
                ),
                io.Combo.Input(
                    "compute_dtype",
                    options=list(_COMPUTE_DTYPES),
                    default="auto",
                ),
                io.Combo.Input(
                    "kv_cache_dtype",
                    options=["auto", "int8", "fp8_e4m3", "bf16"],
                    default="auto",
                    tooltip="'auto' picks INT8 KV cache on <=6 GB VRAM GPUs (halves 32K KV VRAM & bandwidth) and BF16 on larger GPUs.",
                ),
                io.Combo.Input(
                    "moe_kernel",
                    options=["auto_fused_triton", "comfy_kitchen", "eager_dequant"],
                    default="auto_fused_triton",
                    tooltip="GPU-indexed fused Triton 6-expert MoE kernel enables full-model CUDA graphs with zero CPU-GPU sync.",
                ),
                io.Combo.Input(
                    "device_strategy",
                    options=["auto_vram", "lowvram_cpu_embed", "full_gpu", "keep_vision_loaded"],
                    default="auto_vram",
                    tooltip="VRAM placement is handled by ComfyUI's model management. 'full_gpu' forces a full load "
                    "(no lowvram streaming); 'keep_vision_loaded' keeps the DeepEncoder resident while decoding; "
                    "'auto_vram' and 'lowvram_cpu_embed' let ComfyUI decide.",
                ),
            ],
            outputs=[UnlimitedSVGModelIO.Output(display_name="model"), io.Clip.Output(display_name="clip")],
        )

    @classmethod
    def execute(
        cls,
        model_name: str,
        compute_dtype: str = "auto",
        kv_cache_dtype: str = "auto",
        moe_kernel: str = "auto_fused_triton",
        device_strategy: str = "auto_vram",
    ):
        if compute_dtype not in _COMPUTE_DTYPES:
            raise ValueError(f"Unsupported compute_dtype: {compute_dtype!r}")
        path = resolve_model_path(model_name)
        handle = load_unlimited_svg_model(
            path,
            compute_dtype=_COMPUTE_DTYPES[compute_dtype],
            kv_dtype=kv_cache_dtype,
            moe_kernel=moe_kernel,
            device_strategy=device_strategy,
        )
        return io.NodeOutput(handle, SVGTextGeneration(handle))


class UnlimitedSVGEncodeImage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="UnlimitedSVGEncodeImage",
            display_name="Encode Image (Unlimited-SVG DeepEncoder)",
            category="svg/unlimited_svg",
            description="Run DeepEncoder once and cache the 1,057 visual embeddings + pad_box for rapid temperature/seed sweeps.",
            inputs=[
                UnlimitedSVGModelIO.Input("model"),
                io.Image.Input("image"),
                io.Combo.Input(
                    "resolution",
                    options=["2048", "1536", "1280", "1024"],
                    default="2048",
                    tooltip="2048 is the official full-detail global resolution (1,057 tokens); 1024 is a fast 4x-smaller icon mode.",
                ),
                io.Mask.Input("mask", optional=True),
            ],
            outputs=[SVGVisionEmbedsIO.Output(display_name="vision_embeds")],
        )

    @classmethod
    def execute(cls, model: UnlimitedSVGHandle, image: torch.Tensor, resolution: str = "2048", mask=None):
        return io.NodeOutput(_encode_batch(model, image, mask, int(resolution)))


class UnlimitedSVGGenerate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="UnlimitedSVGGenerate",
            display_name="Image to SVG (Unlimited-SVG)",
            category="svg/unlimited_svg",
            description="Convert a raster image (or cached DeepEncoder embeddings) into clean, editable SVG using high-speed CUDA-graphed MoE decoding and lossless SVG speculative decoding.",
            inputs=[
                UnlimitedSVGModelIO.Input("model"),
                io.Image.Input("image", optional=True),
                SVGVisionEmbedsIO.Input("vision_embeds", optional=True),
                io.Combo.Input(
                    "task_preset",
                    options=list(_TASK_PRESETS.keys()),
                    default="technical_cad_chart (T=0.0)",
                    tooltip="Task-tuned decoding preset. Pick 'custom' to use manual temperature/top_p values.",
                ),
                io.Int.Input("max_new_tokens", default=30000, min=1, max=30000, step=1),
                io.Float.Input("temperature", default=0.0, min=0.0, max=2.0, step=0.05),
                io.Float.Input("top_p", default=1.0, min=0.05, max=1.0, step=0.05),
                io.Int.Input("top_k", default=0, min=0, max=200, step=1),
                io.Int.Input("seed", default=0, min=0, max=0xFFFFFFFFFFFFFFFF),
                io.Combo.Input(
                    "resolution",
                    options=["2048", "1536", "1280", "1024"],
                    default="2048",
                    tooltip="Used when `image` is connected directly (ignored when `vision_embeds` is provided).",
                ),
                io.Combo.Input(
                    "speculative_decoding",
                    options=["auto_svg_ngram_trie", "ngram_only", "off"],
                    default="auto_svg_ngram_trie",
                    tooltip="Lossless draft-model-free SVG speculative decoding (2-4x speedup with identical output).",
                ),
                io.Boolean.Input("use_cuda_graph", default=True),
                io.Boolean.Input("auto_crop_viewbox", default=True, tooltip="Remove gray square letterbox from viewBox."),
                io.Boolean.Input("repair_incomplete_svg", default=True, tooltip="Cleanly close open XML tags if max_new_tokens or anti-loop stops early."),
                io.Boolean.Input("anti_loop_guard", default=False, tooltip="Stop early if degenerate repeating path loops occur on photos."),
                io.String.Input("prompt", default=DEFAULT_PROMPT, multiline=False),
                io.Mask.Input("mask", optional=True),
                io.Float.Input("repetition_penalty", default=1.0, min=0.1, max=5.0, step=0.01, optional=True, advanced=True),
                io.Int.Input("no_repeat_ngram", default=0, min=0, max=16, optional=True, advanced=True),
                io.Int.Input("take_tokens", default=0, min=0, max=30000, optional=True, advanced=True),
                io.String.Input("continuation", default="", multiline=True, optional=True, advanced=True),
                io.Boolean.Input("stop_on_svg_close", default=True, optional=True, advanced=True),
            ],
            outputs=[
                io.SVG.Output(display_name="svg"),
                io.String.Output(display_name="svg_code"),
                io.String.Output(display_name="stats_json"),
                io.String.Output(display_name="raw_text"),
                io.String.Output(display_name="continuation"),
            ],
            hidden=[io.Hidden.unique_id, io.Hidden.extra_pnginfo],
        )

    @classmethod
    def execute(
        cls,
        model: UnlimitedSVGHandle,
        image: Optional[torch.Tensor] = None,
        vision_embeds: Optional[dict] = None,
        task_preset: str = "technical_cad_chart (T=0.0)",
        max_new_tokens: int = 30000,
        temperature: float = 0.0,
        top_p: float = 1.0,
        top_k: int = 0,
        seed: int = 0,
        resolution: str = "2048",
        speculative_decoding: str = "auto_svg_ngram_trie",
        use_cuda_graph: bool = True,
        auto_crop_viewbox: bool = True,
        repair_incomplete_svg: bool = True,
        anti_loop_guard: bool = False,
        prompt: str = DEFAULT_PROMPT,
        mask=None,
        repetition_penalty=1.0,
        no_repeat_ngram=0,
        take_tokens=0,
        continuation="",
        stop_on_svg_close=True,
    ):
        if vision_embeds is None and image is None:
            raise ValueError("Connect either `image` or `vision_embeds` to UnlimitedSVGGenerate.")

        preset_t, preset_p, _ = _TASK_PRESETS.get(task_preset, (-1.0, -1.0, 0))
        eff_temp = temperature if preset_t < 0 else preset_t
        eff_top_p = top_p if preset_p < 0 else preset_p

        resume = _parse_continuation(continuation)
        if resume is not None:
            count = (1 if isinstance(vision_embeds, dict) else len(vision_embeds)) if vision_embeds is not None else (
                image.shape[0] if image.ndim == 4 else 1)
            if count != 1:
                raise ValueError("A continuation belongs to one image")
        encoded_batch = _encode_batch(model, image, mask, int(resolution)) if vision_embeds is None else vision_embeds
        if isinstance(encoded_batch, dict):
            encoded_batch = [encoded_batch]
        hidden = getattr(cls, "hidden", None)
        extra = getattr(hidden, "extra_pnginfo", None)
        workflow = extra.get("workflow") if isinstance(extra, dict) else None
        workflow_id = workflow.get("id") if isinstance(workflow, dict) else None
        workflow_id = workflow_id if isinstance(workflow_id, str) else None
        buffers, records = [], []
        for index, encoded in enumerate(encoded_batch):
            if encoded.get("model") is not model:
                raise ValueError("Vision embeddings belong to a different model handle")
            identity = {"image": encoded["fingerprint"], "model": model.fingerprint, "prompt": prompt,
                        "temperature": eff_temp, "top_p": eff_top_p, "top_k": top_k,
                        "repetition_penalty": repetition_penalty, "no_repeat_ngram": no_repeat_ngram,
                        "dtype": str(model.compute_dtype), "device": str(model.load_device)}
            if resume is not None and resume.get("identity") != identity:
                raise ValueError("Continuation settings, model or source image changed")
            raw_text = resume.get("text", "") if resume else ""
            rng = resume.get("rng", "") if resume else ""
            pad_box = encoded["pad_box"] if auto_crop_viewbox else None
            live = LiveSVGStream(model.tokenizer, getattr(hidden, "unique_id", None), pad_box=pad_box, workflow_id=workflow_id)
            live.start(prefix=raw_text, index=index)
            remaining = max_new_tokens
            segments = []
            try:
                while remaining:
                    budget = min(take_tokens or remaining, remaining)
                    raw_text, stats = _decode_embeds(
                        model, encoded["embeds"], prompt, budget, temperature=eff_temp, top_p=eff_top_p,
                        top_k=top_k, seed=seed + index, speculative_mode=speculative_decoding,
                        use_cuda_graph=use_cuda_graph, anti_loop_guard=anti_loop_guard,
                        prefix=raw_text, rng_state=rng, repetition_penalty=repetition_penalty,
                        no_repeat_ngram=no_repeat_ngram, keep_partial_on_cancel=True, stop_on_svg_close=stop_on_svg_close,
                        token_callback=live if live.active else None,
                    )
                    remaining -= stats.generated_tokens
                    rng = stats.rng_state
                    segments.append({key: value for key, value in stats.to_dict().items() if key != "rng_state"})
                    if stats.stopped_reason != "max_tokens" or remaining <= 0:
                        break
                    live.next_take(raw_text, max_new_tokens - remaining)
                reason = stats.stopped_reason
                diagnostic = ""
                try:
                    svg_text, repaired = extract_and_repair_svg(raw_text, repair=repair_incomplete_svg)
                    if pad_box is not None:
                        svg_text = unpad_and_clean_svg(svg_text, pad_box=pad_box, strip_gray_bg=False, round_decimals=-1)
                except (ValueError, SyntaxError) as exc:
                    svg_text, repaired, diagnostic = "", False, str(exc)
                output_index = None
                if svg_text:
                    output_index = len(buffers)
                    buffers.append(BytesIO(svg_text.encode("utf-8")))
                state = {"identity": identity, "text": raw_text, "rng": rng}
                info = {"index": index, "svg_output_index": output_index, "status": reason, "diagnostic": diagnostic, "svg": svg_text,
                        "raw_text": raw_text, "was_repaired": repaired, "segments": segments,
                        "continuation": state if reason not in {"svg_close", "eos", "context_limit"} else None,
                        **count_svg_elements(svg_text)}
                records.append(info)
                live.finish(svg_text or None, sum(part["generated_tokens"] for part in segments), reason,
                            raw=raw_text, continuation=info["continuation"], repaired=repaired, diagnostic=diagnostic)
            except BaseException:
                live.finish(None, 0, "error")
                raise
            if reason == "cancelled":
                break
        summary = json.dumps(records[0] if len(records) == 1 else records, ensure_ascii=False)
        svgs = [record["svg"] for record in records]
        raw = [record["raw_text"] for record in records]
        state = records[0]["continuation"] if len(records) == 1 else None
        results = [generation_result(record) for record in records]
        return io.NodeOutput(io.SVG.Type(buffers), svgs[0] if len(svgs) == 1 else json.dumps(svgs, ensure_ascii=False),
                             summary, raw[0] if len(raw) == 1 else json.dumps(raw, ensure_ascii=False),
                             json.dumps(state, ensure_ascii=False) if state else "", ui={"unlimited_svg_result": results})


class UnlimitedSVGPostProcess(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="UnlimitedSVGPostProcess",
            display_name="Clean & Optimize SVG",
            category="svg/unlimited_svg",
            description="Repair XML, strip gray canvas backgrounds, round float coordinates, and filter paths or text layers.",
            inputs=[
                io.SVG.Input("svg", optional=True),
                io.String.Input("svg_code", default="", multiline=True, optional=True),
                io.Boolean.Input("strip_gray_bg", default=True),
                io.Int.Input("round_decimals", default=2, min=-1, max=6, step=1, tooltip="-1 disables rounding."),
                io.Combo.Input("element_filter", options=["all", "paths_only", "text_only"], default="all"),
                io.Boolean.Input("restore_transparency", default=False, optional=True, advanced=True),
            ],
            outputs=[
                io.SVG.Output(display_name="svg"),
                io.String.Output(display_name="svg_code"),
                io.String.Output(display_name="info_json"),
            ],
        )

    @classmethod
    def execute(
        cls,
        svg: Optional[io.SVG.Type] = None,
        svg_code: str = "",
        strip_gray_bg: bool = True,
        round_decimals: int = 2,
        element_filter: str = "all",
        restore_transparency: bool = False,
    ):
        src = svg_code if svg is None or (not svg.data and svg_code.strip()) else _io_svg_to_string(svg)
        if not src.strip():
            raise ValueError("Provide either `svg` or `svg_code` to UnlimitedSVGPostProcess.")
        repaired, was_repaired = extract_and_repair_svg(src, repair=True)
        cleaned = unpad_and_clean_svg(
            repaired,
            pad_box=None,
            strip_gray_bg=strip_gray_bg,
            round_decimals=round_decimals,
            element_filter=element_filter,
            remove_white_background=restore_transparency,
        )
        info = count_svg_elements(cleaned)
        info["was_repaired"] = was_repaired
        info["bytes_before"] = len(src.encode("utf-8"))
        info["bytes_after"] = len(cleaned.encode("utf-8"))
        return io.NodeOutput(_svg_string_to_io(cleaned), cleaned, json.dumps(info, indent=2))


class UnlimitedSVGRasterize(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="UnlimitedSVGRasterize",
            display_name="Render & Compare SVG",
            category="svg/unlimited_svg",
            description="Rasterize SVG to crisp high-resolution IMAGE + MASK and optionally compute SSIM/PSNR + visual diff heatmap against a reference image.",
            inputs=[
                io.SVG.Input("svg", optional=True),
                io.String.Input("svg_code", default="", multiline=True, optional=True),
                io.Int.Input("width", default=1024, min=64, max=16384, step=64),
                io.Int.Input("height", default=0, min=0, max=16384, step=64, tooltip="0 preserves SVG aspect ratio."),
                io.Combo.Input("background", options=["white", "transparent", "black", "gray"], default="white"),
                io.Image.Input("reference_image", optional=True),
            ],
            outputs=[
                io.Image.Output(display_name="image"),
                io.Mask.Output(display_name="alpha_mask"),
                io.Image.Output(display_name="diff_heatmap"),
                io.String.Output(display_name="metrics_json"),
            ],
        )

    @classmethod
    def execute(
        cls,
        svg: Optional[io.SVG.Type] = None,
        svg_code: str = "",
        width: int = 1024,
        height: int = 0,
        background: str = "white",
        reference_image: Optional[torch.Tensor] = None,
    ):
        src = svg_code if svg is None or (not svg.data and svg_code.strip()) else _io_svg_to_string(svg)
        if not src.strip():
            raise ValueError("Provide either `svg` or `svg_code` to UnlimitedSVGRasterize.")
        img, mask = rasterize_svg(src, width=width, height=height, background=background)
        if reference_image is not None:
            heatmap, metrics = compare_raster_images(img, reference_image)
        else:
            heatmap = torch.zeros_like(img)
            metrics = {}
        return io.NodeOutput(img, mask, heatmap, json.dumps(metrics, indent=2))


class UnlimitedSVGRegionTrace(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="UnlimitedSVGRegionTrace",
            display_name="Region Trace to Master SVG",
            category="svg/unlimited_svg",
            description="Trace masked regions (e.g. from SAM or Layout AI) at full DeepEncoder resolution and composite them into a grouped master SVG.",
            inputs=[
                UnlimitedSVGModelIO.Input("model"),
                io.Image.Input("image"),
                io.Mask.Input("region_masks", tooltip="Batch of binary region masks [N, H, W] (one per object/panel)."),
                io.Int.Input("crop_padding", default=16, min=0, max=256, step=4),
                io.Int.Input("max_tokens_per_region", default=8192, min=256, max=30000, step=256),
                io.Float.Input("temperature", default=0.0, min=0.0, max=2.0, step=0.05),
                io.Int.Input("seed", default=0, min=0, max=0xFFFFFFFFFFFFFFFF),
                io.Combo.Input("speculative_decoding", options=["auto_svg_ngram_trie", "ngram_only", "off"], default="auto_svg_ngram_trie"),
            ],
            outputs=[
                io.SVG.Output(display_name="svg"),
                io.String.Output(display_name="svg_code"),
            ],
        )

    @classmethod
    def execute(
        cls,
        model: UnlimitedSVGHandle,
        image: torch.Tensor,
        region_masks: torch.Tensor,
        crop_padding: int = 16,
        max_tokens_per_region: int = 8192,
        temperature: float = 0.0,
        seed: int = 0,
        speculative_decoding: str = "auto_svg_ngram_trie",
    ):
        if image.ndim == 4 and len(image) != 1:
            raise ValueError("Region trace takes one image. Split the image batch before tracing regions.")
        img = image[0] if image.ndim == 4 else image
        h_img, w_img = int(img.shape[0]), int(img.shape[1])
        masks = region_masks.unsqueeze(0) if region_masks.ndim == 2 else region_masks
        if masks.shape[-2:] != (h_img, w_img):
            masks = torch.nn.functional.interpolate(masks[:, None].float(), size=(h_img, w_img), mode="nearest")[:, 0]
        alpha = img[..., 3].clamp(0, 1) if img.shape[-1] == 4 else None
        if alpha is not None:
            masks = masks.to(device=img.device)

        # Encode every crop first, then decode them all, so ComfyUI swaps the vision tower and
        # the decoder once instead of once per region.
        crops: list[tuple[int, int, int, int, int, dict]] = []
        for idx in range(int(masks.shape[0])):
            m = masks[idx] > 0.5
            if alpha is not None:
                m &= alpha > 0
            ys, xs = torch.where(m)
            if ys.numel() == 0:
                continue
            y0 = max(0, int(ys.min().item()) - crop_padding)
            y1 = min(h_img, int(ys.max().item()) + 1 + crop_padding)
            x0 = max(0, int(xs.min().item()) - crop_padding)
            x1 = min(w_img, int(xs.max().item()) + 1 + crop_padding)
            crop = img[y0:y1, x0:x1, :3].unsqueeze(0)
            visible = masks[idx, y0:y1, x0:x1].float().clamp(0, 1)
            if alpha is not None:
                visible = visible * alpha[y0:y1, x0:x1]
            transparent = 1 - visible
            mm.throw_exception_if_processing_interrupted()
            crops.append((idx, x0, y0, x1, y1, _encode_single_image(model, crop, resolution=2048, mask=transparent)))

        regions_out: list[tuple[int, int, int, int, str, str]] = []
        for idx, x0, y0, x1, y1, encoded in crops:
            raw, _ = _decode_embeds(
                model,
                encoded["embeds"],
                prompt=DEFAULT_PROMPT,
                max_new_tokens=max_tokens_per_region,
                temperature=temperature,
                seed=seed + idx,
                speculative_mode=speculative_decoding,
                use_cuda_graph=True,
            )
            try:
                svg_piece, _ = extract_and_repair_svg(raw, repair=True)
            except (ValueError, SyntaxError) as exc:
                raise ValueError(f"Region {idx + 1} did not yield a valid SVG: {exc}") from exc
            svg_piece = unpad_and_clean_svg(svg_piece, pad_box=encoded["pad_box"], strip_gray_bg=True)
            visible = masks[idx, y0:y1, x0:x1]
            if alpha is not None:
                visible = (visible > 0.5) & (alpha[y0:y1, x0:x1] > 0)
            svg_piece = clip_svg_to_mask(svg_piece, visible)
            regions_out.append((x0, y0, x1 - x0, y1 - y0, svg_piece, f"region_{idx}"))

        if not regions_out:
            master = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w_img} {h_img}" width="{w_img}" height="{h_img}"></svg>'
        else:
            master = composite_region_svgs(w_img, h_img, regions_out)
        return io.NodeOutput(_svg_string_to_io(master), master)
