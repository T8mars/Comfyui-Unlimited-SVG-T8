"""Image preprocessing, SVG extraction/repair, viewBox un-padding, optimization, and raster comparison."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import math
import re
from typing import Optional
from xml.etree import ElementTree as ET

import numpy as np
from PIL import Image, ImageOps
import torch
import torch.nn.functional as F


_SVG_START_RE = re.compile(r"<(?:(?:[^\W\d]|_)[\w.-]*:)?svg(?=[\s/>])")
_TAG_TOKEN_RE = re.compile(r'''<!--.*?-->|<!\[CDATA\[.*?\]\]>|<(/?)((?:[^\W\d]|_)[\w:.-]*)(?:[^<>'"/]|"[^"]*"|'[^']*'|/(?!>))*(/?)>''', re.DOTALL)
_UNSAFE_XML = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)|<\?[^x]", re.I)
_FRAGMENT = re.compile(r"#[\w:.-]+\Z")
_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I)
_SVG_NS = "http://www.w3.org/2000/svg"
_BLOCKED_TAGS = {"script", "foreignobject", "iframe", "object", "embed", "style", "audio", "video", "animate", "animatemotion", "set", "animatetransform"}
_FLOAT_RE = re.compile(r"(?<![a-zA-Z0-9_#-])(-?\d+\.\d{3,})")
_PATH_COMMAND = {"m": 2, "l": 2, "h": 1, "v": 1, "c": 6, "s": 4, "q": 4, "t": 2, "a": 7, "z": 0}
_PATH_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_PATH_SEPARATOR = re.compile(r"[ \t\r\n]*(?:,[ \t\r\n]*)?")
_GRAY_HEX_SET = {"#7f7f7f", "#808080", "#7e7e7e", "rgb(127,127,127)", "rgb(127, 127, 127)", "rgb(128,128,128)"}
_ABSOLUTE_LENGTH = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(px|pt|pc|mm|cm|in|q)?\Z", re.I)
_PIXELS_PER_UNIT = {"px": 1, "pt": 96 / 72, "pc": 16, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96, "q": 96 / 101.6}


@dataclass(frozen=True)
class PadBox:
    """Exact placement of the resized source image inside the square DeepEncoder canvas."""

    x: int
    y: int
    width: int
    height: int
    orig_width: int
    orig_height: int
    canvas_size: int


def tensor_to_pil_rgb_flat(image_tensor: torch.Tensor, mask: Optional[torch.Tensor] = None) -> Image.Image:
    """Convert ComfyUI IMAGE [H, W, C] (float 0..1, RGB or RGBA) to RGB PIL, compositing alpha onto white."""
    if image_tensor.ndim == 4:
        image_tensor = image_tensor[0]
    arr = (image_tensor.detach().cpu().clamp(0.0, 1.0).numpy() * 255.0).round().astype(np.uint8)
    if mask is not None:
        data = mask.detach().float().cpu().reshape(1, 1, *mask.shape[-2:])
        data = F.interpolate(data, size=arr.shape[:2], mode="bilinear", align_corners=False)[0, 0].clamp(0, 1)
        rgb = Image.fromarray(arr[..., :3], mode="RGB")
        white = Image.new("RGB", rgb.size, "white")
        opacity = (1 - data).numpy()
        if arr.shape[-1] == 4:
            opacity = opacity * arr[..., 3]
        else:
            opacity = opacity * 255
        white.paste(rgb, mask=Image.fromarray(opacity.round().astype(np.uint8)))
        return white
    if arr.shape[-1] == 4:
        rgba = Image.fromarray(arr, mode="RGBA")
        white = Image.new("RGB", rgba.size, (255, 255, 255))
        white.paste(rgba, mask=rgba.getchannel("A"))
        return white
    return Image.fromarray(arr[..., :3], mode="RGB")


def prepare_image_for_deepencoder(
    image_tensor: torch.Tensor,
    target_size: int = 2048,
    pad_color: tuple[int, int, int] = (127, 127, 127),
    mask: Optional[torch.Tensor] = None,
) -> tuple[torch.Tensor, PadBox]:
    """Match upstream Unlimited-SVG preprocessing and record the exact un-padding box.

    - Composites alpha onto white.
    - Bicubic aspect-preserving resize so max(W, H) == target_size.
    - Centers on gray (127, 127, 127) canvas.
    - Normalizes with mean=0.5, std=0.5 -> float32 [1, 3, target_size, target_size].
    """
    pil_rgb = tensor_to_pil_rgb_flat(image_tensor, mask)
    orig_w, orig_h = pil_rgb.size
    if min(orig_w, orig_h) * target_size / max(orig_w, orig_h) < 0.5:
        scale = target_size / max(orig_w, orig_h)
        resized = pil_rgb.resize((max(1, round(orig_w * scale)), max(1, round(orig_h * scale))), Image.Resampling.BICUBIC)
    else:
        resized = ImageOps.contain(pil_rgb, (target_size, target_size), Image.Resampling.BICUBIC)
    new_w, new_h = resized.size
    x0 = round((target_size - new_w) * 0.5)
    y0 = round((target_size - new_h) * 0.5)
    padded = Image.new("RGB", (target_size, target_size), pad_color)
    padded.paste(resized, (x0, y0))
    arr = np.asarray(padded, dtype=np.float32) / 255.0
    arr = (arr - 0.5) / 0.5
    tensor = torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).contiguous()
    pad_box = PadBox(
        x=x0,
        y=y0,
        width=new_w,
        height=new_h,
        orig_width=orig_w,
        orig_height=orig_h,
        canvas_size=target_size,
    )
    return tensor, pad_box


def extract_and_repair_svg(raw_text: str, repair: bool = True) -> tuple[str, bool]:
    """Extract one SVG root and repair only a truncated tail with a known tag stack."""
    if len(raw_text) > 12 * 1024 * 1024 or _UNSAFE_XML.search(raw_text):
        raise ValueError("SVG exceeds the input limit or contains a disallowed XML declaration")
    start = _SVG_START_RE.search(raw_text)
    document = raw_text.lstrip("\ufeff \t\r\n")
    if document.startswith("<") and not _SVG_START_RE.match(document):
        try:
            return sanitize_svg(raw_text), False
        except (ET.ParseError, ValueError):
            pass
    if start is None:
        raise ValueError("The output contains no SVG root")
    stack = []
    end = start.start()
    for token in _TAG_TOKEN_RE.finditer(raw_text, end):
        if end == start.start() and token.start() != end:
            break
        closing, name, self_closing = token.groups()
        if name is not None:
            if closing:
                if not stack or name != stack[-1]:
                    break
                stack.pop()
            elif not self_closing:
                stack.append(name)
        end = token.end()
        if not stack:
            return sanitize_svg(raw_text[start.start():end]), False
    if not repair or not stack:
        raise ValueError("The output contains no complete SVG root")
    partial = raw_text[start.start():end] + "".join(f"</{name}>" for name in reversed(stack))
    cleaned = sanitize_svg(partial)
    if not list(ET.fromstring(cleaned)):
        raise ValueError("The incomplete SVG contains no recoverable elements")
    return cleaned, True


def sanitize_svg(svg_text: str) -> str:
    if _UNSAFE_XML.search(svg_text) or len(svg_text) > 12 * 1024 * 1024:
        raise ValueError("SVG exceeds the input limit or contains a disallowed XML declaration")
    root = ET.fromstring(svg_text)
    if root.tag not in ("svg", f"{{{_SVG_NS}}}svg"):
        raise ValueError("Expected an SVG root element")
    ET.register_namespace("", _SVG_NS)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    valid_ns = (_SVG_NS, "http://www.w3.org/1999/xlink", "http://www.w3.org/XML/1998/namespace")
    for parent in list(root.iter()):
        for child in list(parent):
            if (_local_tag(child.tag).lower() in _BLOCKED_TAGS
                    or (child.tag.startswith("{") and not child.tag.startswith(f"{{{_SVG_NS}}}"))):
                parent.remove(child)
        if not parent.tag.startswith("{"):
            parent.tag = f"{{{_SVG_NS}}}{parent.tag}"
        for key, value in list(parent.attrib.items()):
            name = _local_tag(key).lower()
            stripped = value.strip()
            refs = _URL.findall(stripped)
            if (name.startswith("on") or name in {"src", "base"}
                    or (key.startswith("{") and key.split("}", 1)[0][1:] not in valid_ns)
                    or (name == "href" and not _FRAGMENT.fullmatch(stripped))
                    or ("url(" in stripped.lower() and (not refs or any(not _FRAGMENT.fullmatch(v) for _, v in refs)))
                    or (name == "style" and any(x in stripped.lower() for x in ("@", "\\", "/*")))):
                del parent.attrib[key]
    return ET.tostring(root, encoding="unicode")


def _parse_viewbox(root: ET.Element) -> tuple[float, float, float, float]:
    vb = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    if vb:
        try:
            nums = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
        except ValueError:
            nums = []
        if len(nums) == 4 and all(math.isfinite(x) for x in nums) and nums[2] > 0 and nums[3] > 0:
            return nums[0], nums[1], nums[2], nums[3]
    w = _parse_length(root.attrib.get("width"), 300.0) or 300.0
    h = _parse_length(root.attrib.get("height"), 150.0) or 150.0
    return 0.0, 0.0, w, h


def _parse_length(val: Optional[str], default: float) -> float:
    if not val:
        return default
    match = _ABSOLUTE_LENGTH.fullmatch(val.strip())
    numeric = float(match[1]) * _PIXELS_PER_UNIT[(match[2] or "px").lower()] if match else default
    return numeric if math.isfinite(numeric) else default


def svg_viewport(root: ET.Element) -> tuple[float, float]:
    """Return the declared viewport, with the viewBox as the intrinsic fallback."""
    _, _, view_width, view_height = _parse_viewbox(root)
    if any(not 1e-20 <= value <= 1e20 for value in (view_width, view_height)):
        raise ValueError("SVG dimensions are outside the supported range")
    width = _parse_length(root.get("width"), math.nan)
    height = _parse_length(root.get("height"), math.nan)
    if math.isnan(width) and math.isnan(height):
        width, height = view_width, view_height
    elif math.isnan(width):
        width = height * (view_width / view_height)
    elif math.isnan(height):
        height = width * (view_height / view_width)
    if any(not 1e-20 <= value <= 1e20 for value in (width, height)):
        raise ValueError("SVG dimensions are outside the supported range")
    return width, height


def raster_size(root: ET.Element, long_edge: int) -> tuple[int, int]:
    width, height = svg_viewport(root)
    longest = max(width, height)
    return max(1, round(long_edge * (width / longest))), max(1, round(long_edge * (height / longest)))


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _background_rect_bounds(element):
    tag = _local_tag(element.tag)
    if tag == "rect":
        x, y = (_parse_length(element.get(key), math.nan) if key in element.attrib else 0 for key in ("x", "y"))
        width, height = (_parse_length(element.get(key), 0) for key in ("width", "height"))
        return x, y, x + width, y + height
    if tag == "path":
        number = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?"
        rect = re.fullmatch(rf"\s*M\s*({number})[\s,]+({number})\s*H\s*({number})\s*V\s*({number})\s*H\s*({number})\s*Z\s*", element.get("d", ""))
        if rect:
            x, y, right, bottom, left = map(float, rect.groups())
            if x == left and all(math.isfinite(value) for value in (x, y, right, bottom)):
                return min(x, right), min(y, bottom), max(x, right), max(y, bottom)
    return None


def _round_path(value, decimals, fmt):
    parts = []
    index = offset = 0
    command = ""
    changed = False
    while offset < len(value):
        offset = _PATH_SEPARATOR.match(value, offset).end()
        if offset == len(value):
            break
        char = value[offset]
        if char.lower() in _PATH_COMMAND:
            if index:
                return value
            command = char.lower()
            parts.append(char)
            offset += 1
            continue
        if not _PATH_COMMAND.get(command):
            return value
        if command == "a" and index in {3, 4}:
            if char not in "01":
                return value
            parts.append(char)
            offset += 1
        else:
            match = _PATH_NUMBER.match(value, offset)
            if match is None:
                return value
            token = match[0]
            fraction = token.partition(".")[2]
            if fraction.isdigit() and len(fraction) > decimals and math.isfinite(float(token)):
                rounded = fmt.format(float(token))
                if "." in rounded:
                    rounded = rounded.rstrip("0").rstrip(".")
                parts.append(rounded if rounded != "-0" else "0")
                changed = True
            else:
                parts.append(token)
            offset = match.end()
        index = (index + 1) % _PATH_COMMAND[command]
    return " ".join(parts) if changed and not index else value


def unpad_and_clean_svg(
    svg_text: str,
    pad_box: Optional[PadBox] = None,
    strip_gray_bg: bool = True,
    round_decimals: int = 2,
    element_filter: str = "all",
    remove_white_background: bool = False,
) -> str:
    """Crop gray DeepEncoder letterbox from viewBox, strip gray background rects, round floats, and filter elements."""
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    root = ET.fromstring(svg_text)
    vx, vy, vw, vh = _parse_viewbox(root)

    # 1) Strip full-canvas gray letterbox rects emitted because of the (127,127,127) DeepEncoder canvas.
    if (strip_gray_bg or remove_white_background) and not {"clip-path", "mask"}.intersection(root.attrib):
        to_remove = []
        for child in root:
            if _local_tag(child.tag) in {"rect", "path"} and not {
                "class", "clip-path", "display", "fill-opacity", "filter", "id", "mask", "opacity", "rx", "ry", "stroke", "style", "transform", "visibility"
            }.intersection(child.attrib):
                fill = (child.attrib.get("fill") or "").strip().lower()
                allowed = strip_gray_bg and fill in _GRAY_HEX_SET or remove_white_background and fill in {"white", "#fff", "#ffffff", "rgb(255,255,255)"}
                bounds = _background_rect_bounds(child) if allowed else None
                if bounds:
                    left, top, right, bottom = bounds
                    if (left <= vx + .01 * vw and right >= vx + .99 * vw and
                            top <= vy + .01 * vh and bottom >= vy + .99 * vh):
                        to_remove.append(child)
            if _local_tag(child.tag) not in {"metadata", "title", "desc", "defs"}:
                break
        for node in to_remove:
            root.remove(node)

    # 2) Optional element filtering (useful for CAD paths-only or text-only extraction).
    if element_filter != "all":
        _filter_elements_inplace(root, element_filter)

    # 3) Un-pad viewBox from square canvas back to the source image's exact aspect ratio.
    if pad_box is not None:
        sx = vw / float(pad_box.canvas_size)
        sy = vh / float(pad_box.canvas_size)
        nx = vx + pad_box.x * sx
        ny = vy + pad_box.y * sy
        nw = pad_box.width * sx
        nh = pad_box.height * sy
        root.attrib["viewBox"] = " ".join(f"{value:.9g}" for value in (nx, ny, nw, nh))
        root.attrib["width"] = str(pad_box.orig_width)
        root.attrib["height"] = str(pad_box.orig_height)

    ids = {elem.attrib["id"] for elem in root.iter() if "id" in elem.attrib}
    visited = set()
    for elem in root.iter():
        value = elem.get("id")
        if value is None:
            continue
        if value in visited:
            serial = 2
            while f"{value}_{serial}" in ids:
                serial += 1
            elem.set("id", f"{value}_{serial}")
            ids.add(elem.attrib["id"])
        visited.add(value)
    if round_decimals >= 0:
        fmt = f"{{:.{round_decimals}f}}"

        def _round_match(m: re.Match) -> str:
            s = fmt.format(float(m.group(1)))
            if "." in s:
                s = s.rstrip("0").rstrip(".")
            return s if s != "-0" else "0"

        fields = {"viewBox", "points", "x", "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "rx", "ry", "transform", "width", "height", "stroke-width"}
        for elem in root.iter():
            if _local_tag(elem.tag) == "path" and "d" in elem.attrib:
                elem.attrib["d"] = _round_path(elem.attrib["d"], round_decimals, fmt)
            for key in fields.intersection(elem.attrib):
                elem.attrib[key] = _FLOAT_RE.sub(_round_match, elem.attrib[key])
    return ET.tostring(root, encoding="unicode")


def _filter_elements_inplace(root: ET.Element, mode: str) -> None:
    if mode not in {"paths_only", "text_only"}:
        return
    allowed = ({"path", "rect", "circle", "ellipse", "line", "polyline", "polygon"} if mode == "paths_only"
               else {"text", "tspan", "textPath"})
    definitions = {"defs", "symbol", "clipPath", "mask", "filter", "marker", "linearGradient", "radialGradient", "pattern", "style"}
    containers = {"g", "svg", "a", "switch"}
    targets = {element.get("id"): element for element in root.iter() if "id" in element.attrib}

    def matches(element, visited):
        tag = _local_tag(element.tag)
        if tag == "use":
            link = element.get("href") or element.get("{http://www.w3.org/1999/xlink}href", "")
            target = targets.get(link[1:]) if link.startswith("#") else None
            return target is not None and target not in visited and matches(target, visited | {target})
        if tag in containers or tag == "symbol":
            return any(matches(child, visited) for child in element)
        return tag in allowed

    def filter_children(parent):
        for child in list(parent):
            tag = _local_tag(child.tag)
            if tag in definitions:
                continue
            if tag in containers:
                filter_children(child)
                if len(child):
                    continue
            elif matches(child, set()):
                continue
            parent.remove(child)

    filter_children(root)


def count_svg_elements(svg_text: str) -> dict[str, int]:
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError:
        return {"valid_xml": 0, "total_elements": 0, "paths": 0, "texts": 0, "groups": 0}
    total = paths = texts = groups = 0
    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag == "svg":
            continue
        total += 1
        if tag == "path":
            paths += 1
        elif tag in ("text", "tspan"):
            texts += 1
        elif tag == "g":
            groups += 1
    return {"valid_xml": 1, "total_elements": total, "paths": paths, "texts": texts, "groups": groups}


def rasterize_svg(
    svg_text: str,
    width: int = 1024,
    height: int = 0,
    background: str = "white",
    *,
    long_edge: int = 0,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Rasterize SVG to ComfyUI IMAGE [1, H, W, 3] and alpha MASK [1, H, W].

    Uses `resvg_py` (preferred, fast & spec-compliant) or `cairosvg` if installed.
    """
    root = ET.fromstring(sanitize_svg(svg_text))
    vw, vh = svg_viewport(root)
    if long_edge:
        width, height = raster_size(root, long_edge)
    else:
        width = max(1, width or round(vw))
        height = max(1, height or round(width * (vh / vw)))
    if max(width, height) > 16384 or width * height > 32 * 1024 * 1024:
        raise ValueError("SVG raster output exceeds 16,384 pixels per edge or 32 megapixels")
    viewbox = root.attrib.pop("viewbox", None)
    if not root.get("viewBox"):
        root.set("viewBox", viewbox or f"0 0 {vw:g} {vh:g}")
    root.set("width", str(width))
    root.set("height", str(height))
    svg_text = ET.tostring(root, encoding="unicode")
    png_bytes: Optional[bytes] = None

    try:
        import resvg_py

        png_bytes = resvg_py.svg_to_bytes(svg_string=svg_text)
    except ImportError:
        try:
            import cairosvg

            png_bytes = cairosvg.svg2png(bytestring=svg_text.encode("utf-8"))
        except ImportError as exc:
            raise RuntimeError(
                "SVG rasterization requires `resvg-py` (recommended: `pip install resvg-py`) or `cairosvg`."
            ) from exc

    rgba = Image.open(BytesIO(png_bytes)).convert("RGBA")
    if rgba.size != (width, height):
        raise ValueError("SVG renderer returned unexpected output dimensions")
    arr = np.asarray(rgba, dtype=np.float32) / 255.0
    alpha = arr[..., 3]
    rgb = arr[..., :3]

    if background == "white":
        bg = np.ones_like(rgb)
        rgb = rgb * alpha[..., None] + bg * (1.0 - alpha[..., None])
    elif background == "black":
        rgb = rgb * alpha[..., None]
    elif background == "gray":
        bg = np.full_like(rgb, 127.0 / 255.0)
        rgb = rgb * alpha[..., None] + bg * (1.0 - alpha[..., None])
    # "transparent": keep uncomposited RGB alongside alpha mask.

    img_t = torch.from_numpy(np.ascontiguousarray(rgb)).unsqueeze(0)
    mask_t = torch.from_numpy(np.ascontiguousarray(1 - alpha)).unsqueeze(0)
    return img_t, mask_t


def compare_raster_images(
    rendered: torch.Tensor,
    reference: torch.Tensor,
) -> tuple[torch.Tensor, dict[str, float]]:
    """Compute PSNR, windowed SSIM, L1 error, and an amplified visual diff heatmap [1, H, W, 3]."""
    r = rendered[0] if rendered.ndim == 4 else rendered
    ref = reference[0] if reference.ndim == 4 else reference
    r = r[..., :3].float()
    ref = ref[..., :3].to(device=r.device, dtype=r.dtype)

    if ref.shape[:2] != r.shape[:2]:
        ref = F.interpolate(
            ref.permute(2, 0, 1).unsqueeze(0),
            size=(r.shape[0], r.shape[1]),
            mode="bicubic",
            align_corners=False,
        ).squeeze(0).permute(1, 2, 0).clamp(0.0, 1.0)

    diff = (r - ref).abs()
    mae = float(diff.mean().item())
    mse = float(diff.pow(2).mean().item())
    psnr = 100.0 if mse < 1e-10 else 10.0 * math.log10(1.0 / mse)

    # Lightweight 11x11 box-windowed SSIM in pure PyTorch.
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    x = r.permute(2, 0, 1).unsqueeze(0)
    y = ref.permute(2, 0, 1).unsqueeze(0)
    mu_x = F.avg_pool2d(x, 11, stride=1, padding=5)
    mu_y = F.avg_pool2d(y, 11, stride=1, padding=5)
    sig_x = F.avg_pool2d(x * x, 11, stride=1, padding=5) - mu_x * mu_x
    sig_y = F.avg_pool2d(y * y, 11, stride=1, padding=5) - mu_y * mu_y
    sig_xy = F.avg_pool2d(x * y, 11, stride=1, padding=5) - mu_x * mu_y
    ssim_map = ((2 * mu_x * mu_y + c1) * (2 * sig_xy + c2)) / (
        (mu_x * mu_x + mu_y * mu_y + c1) * (sig_x + sig_y + c2) + 1e-8
    )
    ssim = float(ssim_map.mean().clamp(0.0, 1.0).item())

    # Amplified red-yellow error heatmap over dimmed reference.
    err_mag = (diff.mean(dim=-1, keepdim=True) * 4.0).clamp(0.0, 1.0)
    heat = torch.cat((err_mag, (err_mag * 2.0 - 1.0).clamp(0.0, 1.0), torch.zeros_like(err_mag)), dim=-1)
    vis = (ref * 0.35 + heat * 0.65).clamp(0.0, 1.0).unsqueeze(0)

    return vis, {"psnr": round(psnr, 2), "ssim": round(ssim, 4), "mae": round(mae, 4)}


def composite_region_svgs(
    canvas_width: int,
    canvas_height: int,
    regions: list[tuple[int, int, int, int, str, str]],
) -> str:
    """Merge multiple region SVGs `[(x, y, w, h, svg_text, label), ...]` into one grouped master SVG.

    Namespaces `id="..."` / `url(#...)` references per region so gradients and clipPaths never collide.
    """
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    master = ET.Element(
        "{http://www.w3.org/2000/svg}svg",
        {
            "viewBox": f"0 0 {canvas_width} {canvas_height}",
            "width": str(canvas_width),
            "height": str(canvas_height),
        },
    )

    for idx, (rx, ry, rw, rh, svg_text, label) in enumerate(regions):
        prefix = f"r{idx}_"
        sub_root = ET.fromstring(svg_text)
        ids = {element.get("id") for element in sub_root.iter() if "id" in element.attrib}
        for element in sub_root.iter():
            for key, value in list(element.attrib.items()):
                if key == "id":
                    element.set(key, prefix + value)
                elif _local_tag(key) == "href" and value.strip().startswith("#") and value.strip()[1:] in ids:
                    element.set(key, "#" + prefix + value.strip()[1:])
                elif "url(" in value.lower():
                    element.set(key, _URL.sub(lambda match: (
                        f"url(#{prefix}{match[2].strip()[1:]})"
                        if match[2].strip().startswith("#") and match[2].strip()[1:] in ids else match[0]
                    ), value))
        vx, vy, vw, vh = _parse_viewbox(sub_root)
        sx = rw / max(vw, 1e-6)
        sy = rh / max(vh, 1e-6)
        tx = rx - vx * sx
        ty = ry - vy * sy

        group = ET.SubElement(
            master,
            "g",
            {
                "id": label or f"region_{idx}",
                "transform": f"translate({tx:.2f},{ty:.2f}) scale({sx:.5f},{sy:.5f})",
            },
        )
        presentation = {key: value for key, value in sub_root.attrib.items()
                        if key not in {"x", "y", "width", "height", "viewBox", "viewbox", "preserveAspectRatio"}}
        if presentation:
            group = ET.SubElement(group, "g", presentation)
        group.extend(sub_root)

    return ET.tostring(master, encoding="unicode")


def clip_svg_to_mask(svg_text, mask):
    root = ET.fromstring(svg_text)
    x, y, width, height = _parse_viewbox(root)
    bitmap = mask.detach().cpu().numpy() > 0.5
    if bitmap.ndim != 2 or bitmap.size == 0:
        raise ValueError("Region clipping needs a nonempty two-dimensional mask.")
    if bitmap.all():
        return svg_text
    sy, sx = height / bitmap.shape[0], width / bitmap.shape[1]
    paths = []

    def add_runs(runs, end):
        for (left, right), start in runs.items():
            dx, dy = (right - left) * sx, (end - start) * sy
            paths.append(f"M{x + left * sx:.9g} {y + start * sy:.9g}h{dx:.9g}v{dy:.9g}h{-dx:.9g}z")

    # Merge adjoining rows with identical runs. SVG edges lie on pixel boundaries.
    active = {}
    for row, pixels in enumerate(bitmap):
        edges = np.flatnonzero(np.diff(np.pad(pixels, (1, 1))))
        current = {run: active.pop(run, row) for run in zip(edges[::2], edges[1::2])}
        if len(paths) + len(active) + len(current) > 150_000:
            raise ValueError("The region mask has too many disjoint edges. Simplify it or reduce its resolution.")
        add_runs(active, row)
        active = current
    add_runs(active, len(bitmap))
    ids = {element.get("id") for element in root.iter()}
    name = "unlimited_region_mask"
    while name in ids:
        name += "_"
    defs = ET.SubElement(root, f"{{{_SVG_NS}}}defs")
    clip = ET.SubElement(defs, f"{{{_SVG_NS}}}clipPath", id=name)
    ET.SubElement(clip, f"{{{_SVG_NS}}}path", d=" ".join(paths), attrib={"clip-rule": "evenodd"})
    group = ET.SubElement(root, f"{{{_SVG_NS}}}g", attrib={"clip-path": f"url(#{name})"})
    for child in list(root):
        if _local_tag(child.tag) not in {"defs", "title", "desc", "metadata"} and child is not group:
            root.remove(child)
            group.append(child)
    return ET.tostring(root, encoding="unicode")
