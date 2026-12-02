"""Track SVG elements in local video frames and write editable SMIL transforms."""

from fractions import Fraction
from io import BytesIO
import math
from xml.etree import ElementTree as ET

import numpy as np
from PIL import Image
import torch

from .svg_utils import _local_tag, _parse_viewbox, rasterize_svg, sanitize_svg

NS = "http://www.w3.org/2000/svg"
SUPPORT = {"defs", "title", "desc", "metadata", "symbol", "marker", "clipPath", "mask", "pattern",
           "linearGradient", "radialGradient", "filter"}


def _frames(frames, limit=600, minimum=2):
    if frames.ndim != 4 or not minimum <= len(frames) <= limit or frames.shape[-1] < 3:
        raise ValueError(f"Select between {minimum} and {limit} video IMAGE frames")
    if min(frames.shape[1:3]) < 1:
        raise ValueError("Video frames need a positive width and height")
    if frames.shape[0] * frames.shape[1] * frames.shape[2] > 96 * 1024 * 1024:
        raise ValueError("Video exceeds the pixel budget. Resize the frames or shorten the clip.")
    return (frames[..., :3].detach().cpu().clamp(0, 1).numpy() * 255).round().astype(np.uint8)


def _pixel_mapping(root, width, height):
    x, y, w, h = _parse_viewbox(root)
    tokens = root.get("preserveAspectRatio", "").split()
    if tokens and tokens[0] == "defer":
        tokens.pop(0)
    align = tokens[0] if tokens else "xMidYMid"
    scales = width / w, height / h
    if align == "none":
        return (x, y), tuple(1 / value for value in scales)
    if align not in {f"x{horizontal}Y{vertical}" for horizontal in ("Min", "Mid", "Max")
                     for vertical in ("Min", "Mid", "Max")}:
        align = "xMidYMid"
    scale = max(scales) if tokens[1:] == ["slice"] else min(scales)
    fraction = {"Min": 0, "Mid": .5, "Max": 1}
    origin = (x - (width / scale - w) * fraction[align[1:4]],
              y - (height / scale - h) * fraction[align[5:8]])
    return origin, (1 / scale, 1 / scale)


def _tracking_matrix(cv2, previous, current, points):
    if points is None or len(points) < 3:
        return np.eye(2, 3, dtype=np.float32), points
    next_points, flags, _ = cv2.calcOpticalFlowPyrLK(previous, current, points, None)
    if next_points is None:
        return np.eye(2, 3, dtype=np.float32), None
    good = flags.ravel() == 1
    if np.count_nonzero(good) < 3:
        return np.eye(2, 3, dtype=np.float32), None
    matrix, _ = cv2.estimateAffinePartial2D(points[good], next_points[good], method=cv2.RANSAC)
    if matrix is None or not np.isfinite(matrix).all():
        matrix = np.eye(2, 3, dtype=np.float32)
    return matrix, next_points[good].reshape(-1, 1, 2)


def _matrix_values(matrix, origin, pixel_scale, previous_rotation=0):
    vx, vy = origin
    sx, sy = pixel_scale
    rotation = math.degrees(math.atan2(matrix[1, 0], matrix[0, 0]))
    rotation = previous_rotation + math.remainder(rotation - previous_rotation, 360)
    scale = math.hypot(matrix[0, 0], matrix[1, 0])
    tx = matrix[0, 2] * sx + vx - (matrix[0, 0] * vx + matrix[0, 1] * vy)
    ty = matrix[1, 2] * sy + vy - (matrix[1, 0] * vx + matrix[1, 1] * vy)
    return (tx, ty), (rotation,), (scale,)


def _render_frame(root, groups, transforms, width, height):
    for group, trajectory in zip(groups, transforms):
        (x, y), (rotation,), (scale,) = trajectory
        group.attrib["transform"] = f"translate({x} {y}) rotate({rotation}) scale({scale})"
    image, _ = rasterize_svg(ET.tostring(root, encoding="unicode"), width, height)
    return image


def animate_from_frames(svg, frames, fps, pingpong=False):
    if not 1 <= fps <= 60:
        raise ValueError("Choose an animation frame rate between 1 and 60 fps")
    try:
        import cv2
    except ImportError as exc:
        raise RuntimeError("SVG motion tracking requires opencv-python-headless") from exc
    data = _frames(frames)
    h, w = data.shape[1:3]
    factor = min(1.0, 480 / max(h, w))
    dw, dh = max(2, round(w * factor)), max(2, round(h * factor))
    order = list(range(len(data)))
    if pingpong:
        order.extend(range(len(data) - 2, 0, -1))
    if len(order) * dw * dh > 64 * 1024 * 1024:
        raise ValueError("Animated preview exceeds the pixel budget. Shorten the clip.")
    gray = [cv2.cvtColor(cv2.resize(frame, (dw, dh)), cv2.COLOR_RGB2GRAY) for frame in data]
    base = ET.fromstring(sanitize_svg(svg))
    origin, pixel_scale = _pixel_mapping(base, dw, dh)
    nonuniform = not math.isclose(*pixel_scale)
    tracking_origin, tracking_scale = ((0, 0), (1, 1)) if nonuniform else (origin, pixel_scale)
    shapes = [child for child in list(base) if _local_tag(child.tag) not in SUPPORT]
    if not shapes or len(shapes) > 96:
        raise ValueError("Motion tracking expects 1–96 top-level SVG elements or groups")
    groups, trajectories = [], []
    occupied = {node.get("id") for node in base.iter()}
    group_number = 0
    for shape in shapes:
        isolate = ET.Element(base.tag, base.attrib)
        isolate.extend(child for child in list(base) if _local_tag(child.tag) in SUPPORT)
        isolate.append(shape)
        _, transparent = rasterize_svg(ET.tostring(isolate, encoding="unicode"), dw, dh)
        mask = ((1 - transparent[0].numpy()) > 0.1).astype(np.uint8) * 255
        points = cv2.goodFeaturesToTrack(gray[0], 120, 0.005, 3, mask=mask)
        combined = np.eye(3, dtype=np.float64)
        moves = [_matrix_values(combined, tracking_origin, tracking_scale)]
        for previous, current in zip(gray, gray[1:]):
            step, points = _tracking_matrix(cv2, previous, current, points)
            combined = np.vstack((step, [0, 0, 1])) @ combined
            moves.append(_matrix_values(combined, tracking_origin, tracking_scale, moves[-1][1][0]))
        slot = list(base).index(shape)
        base.remove(shape)
        while f"motion_group_{group_number}" in occupied:
            group_number += 1
        group = ET.Element(f"{{{NS}}}g", {"id": f"motion_group_{group_number}"})
        group_number += 1
        if nonuniform:
            x, y = origin
            sx, sy = pixel_scale
            outer = ET.Element(f"{{{NS}}}g", transform=f"translate({x} {y}) scale({sx} {sy})")
            outer.append(group)
            inner = ET.SubElement(group, f"{{{NS}}}g", transform=f"scale({1 / sx} {1 / sy}) translate({-x} {-y})")
            inner.append(shape)
            base.insert(slot, outer)
        else:
            group.append(shape)
            base.insert(slot, group)
        groups.append(group)
        trajectories.append(moves)

    preview = torch.empty((len(order), dh, dw, 3), dtype=torch.float32)
    for index, frame in enumerate(order):
        image = _render_frame(base, groups, [curve[frame] for curve in trajectories], dw, dh)
        preview[index].copy_(image[0])
    for group, curve in zip(groups, trajectories):
        group.attrib.pop("transform", None)
        for component, kind in enumerate(("translate", "rotate", "scale")):
            values = [" ".join(f"{v:.5g}" for v in curve[i][component]) for i in order]
            # Each source frame starts on its frame boundary, including the final hold.
            values.append(values[-1])
            ET.SubElement(group, f"{{{NS}}}animateTransform", {
                "attributeName": "transform", "type": kind, "additive": "sum",
                "repeatCount": "indefinite", "dur": f"{len(order) / fps:.6f}s", "values": ";".join(values),
            })
    return ET.tostring(base, encoding="unicode"), preview


def copy_motion_tag(source, target):
    if _local_tag(source.tag) != "animateTransform":
        return
    attrs = source.attrib
    lengths = {"translate": 2, "rotate": 1, "scale": 1}
    arity = lengths.get(attrs.get("type"))
    if arity is None:
        return
    try:
        seconds = float(attrs["dur"].removesuffix("s"))
        rows = [[float(v) for v in item.split()] for item in attrs["values"].split(";")]
    except (KeyError, ValueError):
        return
    if not (0 < seconds <= 1200 and 2 <= len(rows) <= 1200 and all(
            len(row) == arity and all(math.isfinite(v) and abs(v) < 1e8 for v in row) for row in rows)):
        return
    ET.SubElement(target, f"{{{NS}}}animateTransform", {"attributeName": "transform", "type": attrs["type"],
                  "additive": "sum", "repeatCount": "indefinite", "dur": f"{seconds:g}s",
                  "values": ";".join(" ".join(f"{v:g}" for v in row) for row in rows)})


def encode_webm(frames, fps):
    import av
    from itertools import chain

    frames = iter(frames)
    first = next(frames, None)
    if first is None:
        return b""
    stream = BytesIO()
    with av.open(stream, "w", format="webm") as container:
        track = container.add_stream("libvpx-vp9", rate=Fraction(fps).limit_denominator(1000))
        track.height, track.width = first.shape[:2]
        track.pix_fmt = "yuv420p"
        for frame in chain((first,), frames):
            container.mux(track.encode(av.VideoFrame.from_ndarray(frame, format="rgb24")))
        container.mux(track.encode())
    return stream.getvalue()


def encode_gif(images, fps):
    stream = BytesIO()
    timestamps = [round(index * 100 / fps) * 10 for index in range(len(images) + 1)]
    duration = [end - start for start, end in zip(timestamps, timestamps[1:])]
    images[0].save(stream, "GIF", save_all=True, append_images=images[1:], duration=duration, loop=0)
    return stream.getvalue()


def write_animation(frames, fps, format):
    if not 1 <= fps <= 60:
        raise ValueError("Choose an animation frame rate between 1 and 60 fps")
    data = _frames(frames, limit=1200, minimum=1)
    if format == "webm":
        return encode_webm(data, fps)
    if format != "gif":
        raise ValueError("Expected GIF or WebM")
    images = [Image.fromarray(frame) for frame in data]
    return encode_gif(images, fps)
