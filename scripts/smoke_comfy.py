"""Queue an official-weight SVG workflow on a local ComfyUI server and verify its saved XML."""

import argparse
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw


def write_fixture(path):
    picture = Image.new("RGBA", (600, 400), (0, 0, 0, 0))
    draw = ImageDraw.Draw(picture)
    draw.rounded_rectangle((60, 55, 540, 345), radius=34, fill="#f4e9ce", outline="#17364f", width=8)
    draw.ellipse((142, 112, 278, 248), fill="#df643e", outline="#17364f", width=8)
    draw.polygon([(322, 247), (389, 111), (462, 247)], fill="#238b83", outline="#17364f", width=8)
    draw.text((215, 277), "VECTOR STUDY", fill="#17364f", font_size=24)
    path.parent.mkdir(parents=True, exist_ok=True)
    picture.save(path)


def run(base, input_dir, output_dir, resolution="2048", max_tokens=1800, checkpoint=None, core_text=False):
    def api(path, payload=None):
        req = Request(base + path, json.dumps(payload).encode() if payload is not None else None,
                      {"Content-Type": "application/json"})
        with urlopen(req, timeout=10) as response:
            return json.load(response)

    name = "unlimited-svg-smoke.png"
    write_fixture(input_dir / name)
    meta = api("/object_info/UnlimitedSVGLoader")["UnlimitedSVGLoader"]
    options = meta["input"]["required"]["model_name"][1]["options"]
    model = next(name for name in options if name.endswith(checkpoint or "model-00001-of-000001.safetensors"))
    prefix = "unlimited_svg_smoke/" + time.strftime("%Y%m%d_%H%M%S")
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": name}},
        "2": {"class_type": "UnlimitedSVGLoader", "inputs": {"model_name": model, "compute_dtype": "bfloat16", "kv_cache_dtype": "bf16", "moe_kernel": "auto_fused_triton", "device_strategy": "auto_vram"}},
        "3": {"class_type": "UnlimitedSVGGenerate", "inputs": {"model": ["2", 0], "image": ["1", 0], "mask": ["1", 1], "task_preset": "custom", "max_new_tokens": max_tokens, "temperature": 0, "top_p": 1, "top_k": 0, "seed": 0, "resolution": resolution, "speculative_decoding": "off", "use_cuda_graph": False, "auto_crop_viewbox": True, "repair_incomplete_svg": False, "anti_loop_guard": False, "prompt": "<image> SVG:"}},
        "4": {"class_type": "SaveSVGNode", "inputs": {"svg": ["3", 0], "filename_prefix": prefix}},
        "5": {"class_type": "UnlimitedSVGSavePlain", "inputs": {"svg": ["3", 0], "raw_text": ["3", 3], "filename_prefix": prefix + "_plain"}},
    }
    if core_text:
        graph["3"] = {"class_type": "TextGenerateV2", "inputs": {"clip": ["2", 1], "prompt": "<image> SVG:",
                       "images.image1": ["1", 0], "max_length": max_tokens, "sampling_mode": "off"}}
        graph["6"] = {"class_type": "UnlimitedSVGFromString", "inputs": {"text": ["3", 0], "repair": False}}
        graph["4"]["inputs"]["svg"] = ["6", 0]
        graph["5"]["inputs"].update(svg=["6", 0], raw_text=["3", 0])
    identifier = api("/prompt", {"prompt": graph})["prompt_id"]
    print(f"Queued {identifier}", flush=True)
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        record = api("/history/" + identifier).get(identifier)
        if record:
            if not record["status"]["completed"]:
                raise RuntimeError(json.dumps(record["status"], ensure_ascii=False))
            matches = sorted(output_dir.glob(prefix + "*.svg"))
            if len(matches) < 2:
                raise RuntimeError(f"Expected native and clean SVG saves, found {matches}")
            for item in matches:
                root = ET.parse(item).getroot()
                assert root.tag.endswith("svg") and len(list(root.iter())) > 2
                print(item, len(list(root.iter())), "elements", flush=True)
            return
        time.sleep(2)
    raise TimeoutError("The local SVG workflow did not complete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8188")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resolution", default="2048")
    parser.add_argument("--max-tokens", type=int, default=1800)
    parser.add_argument("--checkpoint", help="Match a model filename suffix")
    parser.add_argument("--core-text", action="store_true", help="Use core Generate Text and the native CLIP adapter")
    args = parser.parse_args()
    run(args.url, args.input, args.output, args.resolution, args.max_tokens, args.checkpoint, args.core_text)
