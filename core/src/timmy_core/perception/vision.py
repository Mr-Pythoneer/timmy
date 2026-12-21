"""Ask the vision model about an image: a short answer, or a point to click.

    await look(cfg, manager, backend, image_path, question, mode="answer"|"point",
               scale=None, origin=None) -> dict

Uses the `vision` role (LFM3-VL-2B, D-19) through ModelManager: `ensure("vision")`
loads it on first use, `use(model)` keeps it from being unloaded mid-request, and the
manager's idle timer unloads it afterwards.

Point mode uses the prompt, sampling and parser that scored 50/50 in
eval/vision/bench_vision.py (lfm3-vl-2b entry of MODELS, build_messages,
parse_point_detailed; run_live.py forces temperature 0 and seed 42). They are copied
here, not imported, so the package does not depend on eval/. Keep the two in step.

Coordinates: the model answers in 0-1000 normalised coordinates. We turn that into
pixels of the original image, and, when the screenshot's `scale` (pixels per point)
and `origin` (screen points of its top-left corner) are known, into global screen
points for input_click: (origin.x + px/scale, origin.y + py/scale).
"""
from __future__ import annotations

import base64
import json
import re
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

VISION_ROLE = "vision"
MAX_SIDE = 1280          # bench screens were 1280x800; bigger images are scaled down first

# ---------------------------------------------------------------- prompts (from bench_vision.py)

# LFM3-VL: the pointing example in Liquid AI's docs (key-concepts/vision-capabilities),
# with the cats/remotes request replaced by the UI instruction.
LFM_POINT_SUFFIX = (
    'Answer in JSON as a list of points: [{"point_2d": [x, y], "label": "<short label>"}, ...] '
    "with x and y as integers normalized to 0-1000."
)

# bench_vision.MODELS["lfm3-vl-2b"]["request"], with run_live.py's temperature 0 + seed 42.
POINT_PARAMS: dict[str, Any] = {"temperature": 0.0, "top_p": 1.0, "top_k": 50, "min_p": 0.0,
                                "repeat_penalty": 1.1, "chat_template_kwargs": {"enable_thinking": False},
                                "max_tokens": 512, "seed": 42}
ANSWER_PARAMS: dict[str, Any] = {"temperature": 0.0, "top_p": 1.0, "top_k": 50, "min_p": 0.0,
                                 "repeat_penalty": 1.1, "chat_template_kwargs": {"enable_thinking": False},
                                 "max_tokens": 200, "seed": 42}

ANSWER_SUFFIX = ("Answer in one or two short sentences, using only what is visible in the image. "
                 "If it is not visible, say so.")


class VisionError(RuntimeError):
    pass


def point_prompt(instruction: str) -> str:
    return f'Point to the UI element to click for this instruction: "{instruction}". {LFM_POINT_SUFFIX}'


def answer_prompt(question: str) -> str:
    return f"{question.strip()}\n{ANSWER_SUFFIX}"


def _data_uri(png_path: Path) -> str:
    data = Path(png_path).read_bytes()
    mime = "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def build_messages(image_path: str | Path, text: str) -> list[dict]:
    """OpenAI-format messages: one user turn, image first, then the text (no system turn)."""
    return [{
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": _data_uri(Path(image_path))}},
            {"type": "text", "text": text},
        ],
    }]


# ---------------------------------------------------------------- parsing (from bench_vision.py)

NUM = r"-?\d+(?:\.\d+)?"
POINT_KEYS = ("point_2d", "point", "click", "coordinate", "coordinates", "position", "center")
BOX_KEYS = ("bbox_2d", "bbox", "box", "bounding_box")


def strip_reasoning(text: str) -> str:
    """Drop a <think>...</think> block. An unfinished one means there is no answer yet."""
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1]
    if "<think>" in text:
        return ""
    return text


def _json_candidates(text: str):
    """Yield every parseable JSON object/array found in the text, outermost first."""
    for start, ch in enumerate(text):
        if ch not in "[{":
            continue
        close = {"[": "]", "{": "}"}
        stack: list[str] = []
        for end in range(start, len(text)):
            c = text[end]
            if c in "[{":
                stack.append(close[c])
            elif c in "]}":
                if not stack or c != stack.pop():
                    break
                if not stack:
                    chunk = text[start:end + 1]
                    for attempt in (chunk, chunk.replace("'", '"')):
                        try:
                            yield json.loads(attempt)
                            break
                        except ValueError:
                            continue
                    break


def _nums(v) -> list[float] | None:
    if isinstance(v, (list, tuple)) and v and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in v):
        return [float(n) for n in v]
    if isinstance(v, dict) and "x" in v and "y" in v:
        return _nums([v["x"], v["y"]])
    return None


def _from_json(obj) -> tuple[list[float], str] | None:
    if isinstance(obj, dict):
        for k in POINT_KEYS:
            if k in obj and (n := _nums(obj[k])) and len(n) in (2, 4):
                return n, f"json:{k}"
        for k in BOX_KEYS:
            if k in obj and (n := _nums(obj[k])) and len(n) in (2, 4):
                return n, f"json:{k}"
        if (n := _nums(obj)) and len(n) == 2:
            return n, "json:x/y"
        for v in obj.values():  # e.g. {"arguments": {"coordinate": [..]}}
            if isinstance(v, (dict, list)) and (r := _from_json(v)):
                return r
    elif isinstance(obj, list):
        if (n := _nums(obj)) and len(n) in (2, 4):
            return n, "json:list"
        for v in obj:
            if r := _from_json(v):
                return r
    return None


_REGEXES = [
    ("box_tokens", re.compile(rf"<\|box_start\|>\s*\(\s*({NUM})\s*,\s*({NUM})\s*\)\s*,?\s*\(\s*({NUM})\s*,\s*({NUM})\s*\)")),
    ("point_tag", re.compile(rf"<point>\s*[\[(]?\s*({NUM})\s*[, ]\s*({NUM})")),
    ("click_call", re.compile(rf"click\s*\(\s*(?:x\s*=\s*)?({NUM})\s*,\s*(?:y\s*=\s*)?({NUM})", re.I)),
    ("x_y_pairs", re.compile(rf"\bx\b\W{{0,4}}({NUM})\W+\by\b\W{{0,4}}({NUM})", re.I)),
    ("bracket4", re.compile(rf"[\[(]\s*({NUM})\s*,\s*({NUM})\s*,\s*({NUM})\s*,\s*({NUM})\s*[\])]")),
    ("bracket2", re.compile(rf"[\[(]\s*({NUM})\s*,\s*({NUM})\s*[\])]")),
]


def _extract(text: str) -> tuple[list[float], str] | None:
    for obj in _json_candidates(text):
        if r := _from_json(obj):
            return r
    for name, rx in _REGEXES:
        if m := rx.search(text):
            return [float(g) for g in m.groups()], name
    return None


def parse_point_detailed(text: str, img_w: int, img_h: int) -> dict | None:
    """Model output -> {x, y (image pixels), raw_xy, format, scale} or None.

    Same rules as bench_vision.parse_point_detailed for lfm3-vl-2b (norm1000 by default;
    fractions mean 0-1, values over 1000 mean pixels; a box becomes its centre).
    """
    if not text:
        return None
    found = _extract(strip_reasoning(text))
    if not found:
        return None
    nums, fmt = found
    if len(nums) == 4:  # a box: click its centre
        nums = [(nums[0] + nums[2]) / 2, (nums[1] + nums[3]) / 2]
        fmt += "(box→centre)"
    x, y = nums
    scale = "norm1000"
    if max(x, y) <= 1.0 and any(not float(v).is_integer() for v in (x, y)):
        scale = "norm1"
    elif x > 1000 or y > 1000:
        scale = "pixels"
    if scale == "norm1000":
        px, py = x / 1000 * img_w, y / 1000 * img_h
    elif scale == "norm1":
        px, py = x * img_w, y * img_h
    else:
        px, py = x, y
    return {"x": px, "y": py, "raw_xy": [x, y], "format": fmt, "scale": scale}


def parse_point(text: str, img_w: int, img_h: int) -> tuple[float, float] | None:
    d = parse_point_detailed(text, img_w, img_h)
    return (d["x"], d["y"]) if d else None


def _label(text: str) -> str | None:
    for obj in _json_candidates(strip_reasoning(text or "")):
        items = obj if isinstance(obj, list) else [obj]
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("label"), str):
                return it["label"]
    return None


# ---------------------------------------------------------------- image helpers

def image_size(path: str | Path) -> tuple[int, int]:
    """(width, height) in pixels. PNG is read from its header; anything else via sips."""
    p = Path(path)
    with open(p, "rb") as f:
        head = f.read(32)
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        w, h = struct.unpack(">II", head[16:24])
        return int(w), int(h)
    out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(p)],
                         capture_output=True, text=True, timeout=20)
    w = re.search(r"pixelWidth:\s*(\d+)", out.stdout)
    h = re.search(r"pixelHeight:\s*(\d+)", out.stdout)
    if not (w and h):
        raise VisionError(f"can't read the size of {p} (not an image?)")
    return int(w.group(1)), int(h.group(1))


def _downscale(path: Path, max_side: int, tmpdir: Path) -> Path:
    """A copy of `path` whose longest side is max_side (sips keeps the aspect ratio)."""
    out = tmpdir / "look.png"
    r = subprocess.run(["sips", "-s", "format", "png", "-Z", str(max_side), str(path), "--out", str(out)],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not out.exists():
        raise VisionError(f"sips could not resize {path}: {r.stderr.strip()[:200]}")
    return out


def to_screen(px: float, py: float, scale: float | None, origin: list[float] | tuple[float, float] | None
              ) -> list[float] | None:
    """Image pixel -> global screen point, or None when the screenshot geometry is unknown."""
    if not scale:
        return None
    ox, oy = (origin or (0.0, 0.0))[:2]
    return [round(ox + px / float(scale), 1), round(oy + py / float(scale), 1)]


# ---------------------------------------------------------------- look

async def look(cfg: Any, manager: Any, backend: Any, image_path: str | Path, question: str,
               mode: str = "answer", *, scale: float | None = None,
               origin: list[float] | tuple[float, float] | None = None,
               max_side: int = MAX_SIDE) -> dict[str, Any]:
    """Ask the vision model about one image.

    mode="answer": {answer, point: None, ...}
    mode="point":  question is the instruction ("Click the Wi-Fi toggle");
                   {answer: <label or raw text>, point: [x, y] screen points | None,
                    pixel: [px, py] in the original image | None, ...}
    Always also: mode, model, latency_s (model call only), load_s, image_w, image_h,
    sent_w, sent_h, raw.
    """
    if mode not in ("answer", "point"):
        raise ValueError(f"mode must be 'answer' or 'point', not {mode!r}")
    if not str(question or "").strip():
        raise ValueError("question is empty")
    path = Path(image_path).expanduser()
    if not path.is_file():
        raise VisionError(f"{path} does not exist")
    img_w, img_h = image_size(path)

    with tempfile.TemporaryDirectory(prefix="timmy-look-") as td:
        send = path
        if max_side and max(img_w, img_h) > max_side:
            send = _downscale(path, max_side, Path(td))
        sent_w, sent_h = image_size(send)
        text = point_prompt(question) if mode == "point" else answer_prompt(question)
        body = {"messages": build_messages(send, text),
                **json.loads(json.dumps(POINT_PARAMS if mode == "point" else ANSWER_PARAMS))}

        t0 = time.monotonic()
        model = await manager.ensure(VISION_ROLE)
        load_s = time.monotonic() - t0
        t1 = time.monotonic()
        async with manager.use(model):
            resp = await backend.chat(model, body)
        latency = time.monotonic() - t1

    try:
        raw = resp["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise VisionError(f"unexpected reply from {model}: {str(resp)[:200]}") from e

    out: dict[str, Any] = {"mode": mode, "model": model, "latency_s": round(latency, 3),
                           "load_s": round(load_s, 3), "image_w": img_w, "image_h": img_h,
                           "sent_w": sent_w, "sent_h": sent_h, "raw": raw, "point": None}
    if mode == "answer":
        out["answer"] = strip_reasoning(raw).strip()
        return out

    parsed = parse_point_detailed(raw, sent_w, sent_h)
    out["answer"] = _label(raw) or strip_reasoning(raw).strip()
    if parsed is None:
        out["pixel"] = None
        out["format"] = None
        return out
    fx, fy = img_w / sent_w, img_h / sent_h  # back to the original image's pixels
    px, py = parsed["x"] * fx, parsed["y"] * fy
    out["pixel"] = [round(px, 1), round(py, 1)]
    out["point"] = to_screen(px, py, scale, origin)
    out["format"] = parsed["format"]
    out["coord_scale"] = parsed["scale"]
    out["raw_xy"] = parsed["raw_xy"]
    return out
