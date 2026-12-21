"""Screen-grounding benchmark for Timmy's vision models.

Question it answers: given a screenshot and "Click the trash icon", does the
model return a point that lands on the trash icon?

    build_messages(model, png_path, instruction) -> OpenAI chat messages
    parse_point(model, text, img_w, img_h)       -> (x, y) in image pixels, or None
    await run(chat_fn, models, out_json)          -> scores every target, writes JSON + Markdown

`chat_fn(model, messages) -> (text, seconds)` is supplied by the caller (sync or
async). It should send the messages to llama-server's /v1/chat/completions and
return the assistant text. `request_params(model)` gives the per-model sampling
and chat-template settings from each model card, to merge into the request body.

Self-test without any model:
    cd /Users/skyler/timmy/core && uv run --no-sync python ../eval/vision/bench_vision.py --fake
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import inspect
import json
import math
import random
import re
import statistics
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Awaitable, Callable

HERE = Path(__file__).resolve().parent
TARGETS_JSON = HERE / "targets.json"
KINDS = ("text", "icon", "positional")

# --------------------------------------------------------------------------------------
# Per-model prompt and coordinate format.
#
# All four models answer in 0-1000 normalised coordinates (x first): 0 = left/top edge,
# 1000 = right/bottom edge, independent of the image's pixel size.
# --------------------------------------------------------------------------------------

# Holo2: exact prompt from H Company's cookbook (holo2/holo_2_localization_*.ipynb).
# The cookbook interpolates `ClickCoordinates.model_json_schema()` into an f-string,
# so the model was shown the Python repr of the pydantic schema below.
HOLO2_SCHEMA = (
    "{'properties': {'x': {'description': 'The x coordinate, normalized between 0 and 1000.', "
    "'maximum': 1000, 'minimum': 0, 'title': 'X', 'type': 'integer'}, 'y': {'description': "
    "'The y coordinate, normalized between 0 and 1000.', 'maximum': 1000, 'minimum': 0, "
    "'title': 'Y', 'type': 'integer'}}, 'required': ['x', 'y'], 'title': 'ClickCoordinates', "
    "'type': 'object'}"
)
HOLO2_PROMPT = (
    "Localize an element on the GUI image according to the provided target and output a click position.\n"
    f" * You must output a valid JSON following the format: {HOLO2_SCHEMA}\n"
    " Your target is:"
)

# LFM3-VL: the pointing example in Liquid AI's docs (key-concepts/vision-capabilities),
# with the cats/remotes request replaced by the UI instruction.
LFM_POINT_SUFFIX = (
    'Answer in JSON as a list of points: [{"point_2d": [x, y], "label": "<short label>"}, ...] '
    "with x and y as integers normalized to 0-1000."
)

# Qwen3.5: the card has no grounding prompt. This follows the Qwen3-VL 2D-grounding
# cookbook convention (point_2d, relative 0-1000), which Qwen3.5 is assumed to share.
QWEN_PROMPT = (
    'Locate the UI element in this screenshot that should be clicked for this instruction: "{instruction}"\n'
    'Output its point coordinates in JSON format: [{{"point_2d": [x, y], "label": "<short label>"}}]\n'
    "x and y are integers in relative coordinates from 0 to 1000."
)

MODELS: dict[str, dict[str, Any]] = {
    "qwen3.5-4b": {
        "hf": "Qwen/Qwen3.5-4B",
        "coords": "norm1000",
        "system": None,
        "prompt": lambda instr: QWEN_PROMPT.format(instruction=instr),
        "prompt_status": "designed (card has none); Qwen3-VL point_2d convention",
        "sources": [
            "https://huggingface.co/Qwen/Qwen3.5-4B",
            "https://github.com/QwenLM/Qwen3-VL/blob/main/cookbooks/2d_grounding.ipynb",
            "https://github.com/QwenLM/Qwen3-VL/blob/main/cookbooks/computer_use.ipynb",
        ],
        # Card: instruct (non-thinking) mode, general tasks.
        "request": {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0,
                    "presence_penalty": 1.5, "chat_template_kwargs": {"enable_thinking": False}},
        "thinking_kwargs": {"enable_thinking": True},
    },
    "lfm3-vl-2b": {
        "hf": "LiquidAI/LFM3-VL-2B",
        "coords": "norm1000",
        "system": None,
        "prompt": lambda instr: f'Point to the UI element to click for this instruction: "{instr}". {LFM_POINT_SUFFIX}',
        "prompt_status": "official pointing format (Liquid docs), target text adapted",
        "sources": [
            "https://huggingface.co/LiquidAI/LFM3-VL-2B",
            "https://docs.liquid.ai/lfm/key-concepts/vision-capabilities",
        ],
        "request": {"temperature": 0.1, "top_p": 1.0, "top_k": 50, "min_p": 0.0,
                    "repeat_penalty": 1.1, "chat_template_kwargs": {"enable_thinking": False}},
        "thinking_kwargs": {"enable_thinking": True},
    },
    "holo2-4b": {
        "hf": "Hcompany/Holo2-4B",
        "coords": "norm1000",
        "system": None,
        "prompt": lambda instr: f"{HOLO2_PROMPT}\n{instr}",
        "prompt_status": "official (H Company cookbook)",
        "sources": [
            "https://huggingface.co/Hcompany/Holo2-4B",
            "https://github.com/hcompai/hai-cookbook/blob/main/holo2/holo_2_localization_hosted_api.ipynb",
            "https://github.com/hcompai/hai-cookbook/blob/main/holo2/deploy_with_vllm.md",
        ],
        # Cookbook gives no sampling values; greedy. Holo2 thinks by default; its
        # template switch is `thinking` (not `enable_thinking`).
        "request": {"temperature": 0.0, "chat_template_kwargs": {"thinking": False}},
        "thinking_kwargs": {"thinking": True},
    },
    "lfm3-omni-2b": {
        "hf": "LiquidAI/LFM3-Omni-2B",
        "coords": "norm1000",
        # Card: image-grounding system prompt + "Respond in text." to force text output.
        "system": "Answer questions about the provided image. Base every answer only on what can be seen. Respond in text.",
        "prompt": lambda instr: f'Point to the UI element to click for this instruction: "{instr}". {LFM_POINT_SUFFIX}',
        "prompt_status": "card has none; borrows the LFM3-VL pointing format",
        "sources": [
            "https://huggingface.co/LiquidAI/LFM3-Omni-2B",
            "https://docs.liquid.ai/lfm/key-concepts/vision-capabilities",
        ],
        "request": {"temperature": 0.0},  # card: "greedy decoding works well" for text output
        "thinking_kwargs": None,
    },
}


def request_params(model: str, thinking: bool = False) -> dict[str, Any]:
    """Card-recommended extra body fields for /v1/chat/completions (llama-server names)."""
    spec = MODELS[model]
    params = json.loads(json.dumps(spec["request"]))
    if thinking and spec.get("thinking_kwargs"):
        params["chat_template_kwargs"] = dict(spec["thinking_kwargs"])
    params["max_tokens"] = 8192 if thinking else 512
    return params


# --------------------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------------------

@lru_cache(maxsize=32)
def _data_uri(png_path: str) -> str:
    data = Path(png_path).read_bytes()
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def build_messages(model_name: str, png_path: str | Path, instruction: str) -> list[dict]:
    """OpenAI-format chat messages: optional system turn, then image followed by text."""
    spec = MODELS[model_name]
    msgs: list[dict] = []
    if spec["system"]:
        msgs.append({"role": "system", "content": spec["system"]})
    msgs.append({
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": _data_uri(str(Path(png_path).resolve()))}},
            {"type": "text", "text": spec["prompt"](instruction)},
        ],
    })
    return msgs


# --------------------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------------------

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


def parse_point_detailed(model_name: str, text: str, img_w: int, img_h: int) -> dict | None:
    """Like parse_point, but also says which format matched and which scale was assumed."""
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
    scale = MODELS[model_name]["coords"] if model_name in MODELS else "norm1000"
    if max(x, y) <= 1.0 and any(not float(v).is_integer() for v in (x, y)):
        scale = "norm1"  # fractions like 0.42
    elif scale == "norm1000" and (x > 1000 or y > 1000):
        scale = "pixels"  # cannot be 0-1000, so the model answered in pixels
    if scale == "norm1000":
        px, py = x / 1000 * img_w, y / 1000 * img_h
    elif scale == "norm1":
        px, py = x * img_w, y * img_h
    else:
        px, py = x, y
    return {"x": px, "y": py, "raw_xy": [x, y], "format": fmt, "scale": scale}


def parse_point(model_name: str, text: str, img_w: int, img_h: int) -> tuple[float, float] | None:
    """Model output -> click point in image pixels (x right, y down), or None."""
    d = parse_point_detailed(model_name, text, img_w, img_h)
    return (d["x"], d["y"]) if d else None


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------

def score_point(pt: tuple[float, float] | None, bbox: list[float]) -> dict:
    if pt is None:
        return {"hit": False, "dist_center": None, "dist_edge": None}
    x, y = pt
    x0, y0, x1, y1 = bbox
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    dx = max(x0 - x, 0.0, x - x1)
    dy = max(y0 - y, 0.0, y - y1)
    return {
        "hit": x0 <= x <= x1 and y0 <= y <= y1,
        "dist_center": round(math.hypot(x - cx, y - cy), 1),
        "dist_edge": round(math.hypot(dx, dy), 1),  # 0 when inside
    }


def load_targets(path: Path = TARGETS_JSON) -> list[dict]:
    return json.loads(Path(path).read_text())["targets"]


def _acc(rows: list[dict]) -> dict:
    n = len(rows)
    hits = sum(r["hit"] for r in rows)
    return {"n": n, "hits": hits, "accuracy": round(hits / n, 3) if n else None}


def summarize(results: list[dict]) -> dict:
    out: dict[str, Any] = {}
    for model in dict.fromkeys(r["model"] for r in results):
        rows = [r for r in results if r["model"] == model]
        lat = [r["latency_s"] for r in rows if r["latency_s"] is not None]
        dists = [r["dist_center"] for r in rows if r["dist_center"] is not None]
        out[model] = {
            **_acc(rows),
            "parse_failures": sum(1 for r in rows if r["error"] is None and r["point"] is None),
            "errors": sum(1 for r in rows if r["error"] is not None),
            "mean_latency_s": round(statistics.mean(lat), 3) if lat else None,
            "median_latency_s": round(statistics.median(lat), 3) if lat else None,
            "median_dist_center_px": round(statistics.median(dists), 1) if dists else None,
            "by_kind": {k: _acc([r for r in rows if r["kind"] == k]) for k in KINDS},
            "by_page": {p: _acc([r for r in rows if r["page"] == p])
                        for p in dict.fromkeys(r["page"] for r in rows)},
        }
    return out


def _pct(a: dict) -> str:
    return "–" if a["accuracy"] is None else f"{100 * a['accuracy']:.0f}% ({a['hits']}/{a['n']})"


def markdown_table(summary: dict) -> str:
    lines = [
        "| Model | Overall | Text | Icon | Positional | Parse fails | Errors | Mean latency | Median dist to centre |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m, s in summary.items():
        lat = "–" if s["mean_latency_s"] is None else f"{s['mean_latency_s']:.2f} s"
        dist = "–" if s["median_dist_center_px"] is None else f"{s['median_dist_center_px']:.0f} px"
        k = s["by_kind"]
        lines.append(f"| {m} | {_pct(s)} | {_pct(k['text'])} | {_pct(k['icon'])} | {_pct(k['positional'])} "
                     f"| {s['parse_failures']} | {s['errors']} | {lat} | {dist} |")
    pages = list(dict.fromkeys(p for s in summary.values() for p in s["by_page"]))
    lines += ["", "| Model | " + " | ".join(pages) + " |", "|---|" + "---|" * len(pages)]
    for m, s in summary.items():
        lines.append(f"| {m} | " + " | ".join(_pct(s["by_page"][p]) if p in s["by_page"] else "–" for p in pages) + " |")
    return "\n".join(lines) + "\n"


ChatFn = Callable[[str, list[dict]], "tuple[str, float] | Awaitable[tuple[str, float]]"]


async def run(chat_fn: ChatFn, models: list[str], out_json: str | Path, *,
              targets_path: str | Path = TARGETS_JSON, limit: int | None = None,
              md_path: str | Path | None = None, verbose: bool = True) -> dict:
    """Score every target for every model (model by model, so each is loaded once).

    Writes `out_json` ({"summary", "results"}) after each model, and a Markdown table
    to `md_path` (default: out_json with .md). Returns the same dict.
    """
    unknown = [m for m in models if m not in MODELS]
    if unknown:
        raise ValueError(f"unknown model(s) {unknown}; known: {list(MODELS)}")
    targets = load_targets(Path(targets_path))[:limit]
    base = Path(targets_path).resolve().parent
    out_json = Path(out_json)
    md_path = Path(md_path) if md_path else out_json.with_suffix(".md")
    results: list[dict] = []
    report: dict = {}

    for model in models:
        for i, t in enumerate(targets, 1):
            png = base / t["png"]
            messages = build_messages(model, png, t["instruction"])
            text, secs, err, parsed = None, None, None, None
            try:
                reply = chat_fn(model, messages)
                if inspect.isawaitable(reply):
                    reply = await reply
                text, secs = reply
                parsed = parse_point_detailed(model, text or "", t["img_w"], t["img_h"])
            except Exception as e:  # keep going; one bad request should not end the run
                err = f"{type(e).__name__}: {e}"
            pt = (parsed["x"], parsed["y"]) if parsed else None
            results.append({
                "model": model, "id": t["id"], "page": t["page"], "kind": t["kind"],
                "instruction": t["instruction"], "bbox": t["bbox"],
                "point": [round(pt[0], 1), round(pt[1], 1)] if pt else None,
                "parse_format": parsed["format"] if parsed else None,
                "scale": parsed["scale"] if parsed else None,
                **score_point(pt, t["bbox"]),
                "latency_s": round(secs, 3) if secs is not None else None,
                "raw": text, "error": err,
            })
            if verbose:
                r = results[-1]
                mark = "ERR " if err else ("HIT " if r["hit"] else ("MISS" if pt else "NOPARSE"))
                print(f"[{model}] {i:2d}/{len(targets)} {mark:7s} {t['id']}", file=sys.stderr)
        report = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "models": models,
                  "targets": str(Path(targets_path)), "summary": summarize(results), "results": results}
        out_json.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
        md_path.write_text("# Screen-grounding results\n\n" + markdown_table(report["summary"]))
    return report


# --------------------------------------------------------------------------------------
# Optional live chat_fn for llama-server (not used by --fake)
# --------------------------------------------------------------------------------------

def openai_chat_fn(base_url: str = "http://127.0.0.1:8080/v1", model_ids: dict[str, str] | None = None,
                   thinking: bool = False, timeout: float = 300.0):
    """Build an async chat_fn that POSTs to an OpenAI-compatible /chat/completions.

    model_ids maps our names to the server's model ids (default: same name).
    """
    import httpx

    async def chat(model: str, messages: list[dict]) -> tuple[str, float]:
        body = {"model": (model_ids or {}).get(model, model), "messages": messages,
                **request_params(model, thinking=thinking)}
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(base_url.rstrip("/") + "/chat/completions", json=body)
            r.raise_for_status()
        secs = time.perf_counter() - t0
        return r.json()["choices"][0]["message"].get("content") or "", secs

    return chat


# --------------------------------------------------------------------------------------
# Fake mode: synthetic replies in each model's native format
# --------------------------------------------------------------------------------------

def _to_norm(px: float, size: int) -> int:
    return max(0, min(1000, round(px / size * 1000)))


def fake_reply(model: str, t: dict, outcome: str, rng: random.Random) -> str:
    """outcome: 'hit' (inside the box), 'miss' (clearly outside) or 'junk' (unparseable)."""
    w, h = t["img_w"], t["img_h"]
    x0, y0, x1, y1 = t["bbox"]
    if outcome == "junk":
        return rng.choice(["I'm sorry, I can't find that element on the screen.",
                           "<think>\nThe user wants me to find the element. Let me look at the toolbar",
                           "The element is near the top of the window."])
    if outcome == "hit":  # inner 60% of the box, so 0-1000 rounding cannot push it out
        px = rng.uniform(x0 + 0.2 * (x1 - x0), x1 - 0.2 * (x1 - x0))
        py = rng.uniform(y0 + 0.2 * (y1 - y0), y1 - 0.2 * (y1 - y0))
    else:
        while True:
            px, py = rng.uniform(5, w - 5), rng.uniform(5, h - 5)
            if score_point((px, py), t["bbox"])["dist_edge"] > 40:
                break
    nx, ny = _to_norm(px, w), _to_norm(py, h)
    label = t["instruction"].removeprefix("Click the ").split(" ")[0].lower()
    if model == "qwen3.5-4b":
        return f'```json\n[\n\t{{"point_2d": [{nx}, {ny}], "label": "{label}"}}\n]\n```'
    if model == "lfm3-vl-2b":
        return f'[{{"point_2d": [{nx}, {ny}], "label": "{label}"}}]'
    if model == "holo2-4b":
        return f'<think>\nThe target is the {label}. I will click its centre.\n</think>\n{{"x": {nx}, "y": {ny}}}'
    if model == "lfm3-omni-2b":
        return f'Here is the point:\n[{{"point_2d": [{nx}, {ny}], "label": "{label}"}}]'
    raise KeyError(model)


PARSER_CASES = [  # (model, text, expected pixel point on 1280x800, or None)
    ("holo2-4b", '{"x": 500, "y": 250}', (640, 200)),
    ("holo2-4b", "<think>scan the toolbar</think>\n{'x': 100, 'y': 1000}", (128, 800)),
    ("holo2-4b", "<think>still thinking, ran out of tokens", None),
    ("holo2-4b", "Click(250, 500)", (320, 400)),
    ("qwen3.5-4b", '```json\n[{"point_2d": [250, 750], "label": "save"}]\n```', (320, 600)),
    ("qwen3.5-4b", '[{"bbox_2d": [100, 100, 300, 300], "label": "x"}]', (256, 160)),
    ("qwen3.5-4b", '<tool_call>{"name": "computer_use", "arguments": {"action": "left_click", "coordinate": [500, 500]}}</tool_call>', (640, 400)),
    ("qwen3.5-4b", "<|box_start|>(100,200),(300,400)<|box_end|>", (256, 240)),
    ("lfm3-vl-2b", '[{"point_2d": [1000, 0], "label": "close"}]', (1280, 0)),
    ("lfm3-vl-2b", '{"point": [0.25, 0.5]}', (320, 400)),           # fractions -> 0-1 scale
    ("lfm3-vl-2b", '{"x": 1100, "y": 640}', (1100, 640)),            # > 1000 -> pixels
    ("lfm3-vl-2b", "<point>500 500</point>", (640, 400)),
    ("lfm3-omni-2b", "The button is at (750, 125).", (960, 100)),
    ("lfm3-omni-2b", "x=500, y=500", (640, 400)),
    ("lfm3-omni-2b", "I cannot see a trash icon.", None),
    ("lfm3-omni-2b", "", None),
]


def check_parser() -> list[str]:
    failures = []
    for model, text, want in PARSER_CASES:
        got = parse_point(model, text, 1280, 800)
        ok = (got is None and want is None) or (
            got is not None and want is not None and abs(got[0] - want[0]) < 0.6 and abs(got[1] - want[1]) < 0.6)
        if not ok:
            failures.append(f"{model}: {text!r} -> {got}, expected {want}")
    return failures


async def fake_run(out_json: Path, models: list[str], seed: int = 7) -> dict:
    targets = load_targets()
    plan: dict[tuple[str, str], str] = {}
    rng = random.Random(seed)

    def fake_chat(model: str, messages: list[dict]) -> tuple[str, float]:
        instr_text = messages[-1]["content"][1]["text"]
        t = max((t for t in targets if t["instruction"] in instr_text), key=lambda t: len(t["instruction"]))
        outcome = rng.choices(["hit", "miss", "junk"], weights=[70, 20, 10])[0]
        plan[(model, t["id"])] = outcome
        return fake_reply(model, t, outcome, rng), rng.uniform(0.4, 3.0)

    report = await run(fake_chat, models, out_json, verbose=False)
    mismatches = []
    for r in report["results"]:
        want = plan[(r["model"], r["id"])]
        got = "junk" if r["point"] is None else ("hit" if r["hit"] else "miss")
        if want != got:
            mismatches.append(f"{r['model']}/{r['id']}: planned {want}, scored {got} (raw {r['raw']!r})")
    report["fake_check"] = {"planned": {m: {o: sum(1 for (mm, _), v in plan.items() if mm == m and v == o)
                                             for o in ("hit", "miss", "junk")} for m in models},
                            "mismatches": mismatches}
    out_json.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fake", action="store_true", help="synthetic replies; no model, no network")
    ap.add_argument("--live", metavar="BASE_URL", help="query an OpenAI-compatible server, e.g. http://127.0.0.1:8080/v1")
    ap.add_argument("--models", default=",".join(MODELS), help="comma-separated model names")
    ap.add_argument("--out", default=None, help="results JSON path")
    ap.add_argument("--limit", type=int, default=None, help="only the first N targets")
    ap.add_argument("--thinking", action="store_true", help="(--live) turn on the model's thinking mode")
    args = ap.parse_args()
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    if args.fake:
        fails = check_parser()
        print(f"parser cases: {len(PARSER_CASES) - len(fails)}/{len(PARSER_CASES)} ok")
        for f in fails:
            print("  FAIL", f)
        out = Path(args.out or HERE / "results" / "fake_results.json")
        out.parent.mkdir(exist_ok=True)
        report = asyncio.run(fake_run(out, models))
        print(markdown_table(report["summary"]))
        fc = report["fake_check"]
        print("planned outcomes:", json.dumps(fc["planned"]))
        print(f"scoring mismatches vs plan: {len(fc['mismatches'])}")
        for m in fc["mismatches"]:
            print("  ", m)
        print(f"wrote {out} and {out.with_suffix('.md')}")
        sys.exit(1 if fails or fc["mismatches"] else 0)
    elif args.live:
        out = Path(args.out or HERE / "results" / f"results_{time.strftime('%Y%m%d_%H%M%S')}.json")
        out.parent.mkdir(exist_ok=True)
        report = asyncio.run(run(openai_chat_fn(args.live, thinking=args.thinking), models, out, limit=args.limit))
        print(markdown_table(report["summary"]))
        print(f"wrote {out}")
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
