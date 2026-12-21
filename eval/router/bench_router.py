"""Phase 1 benchmark: which tiny model should be Timmy's chat voice + router?

Two jobs, both measured on the same candidates:
1. Router: classify each of the 140 labelled prompts (prompts.yaml) into
   {"route": "chat"|"tool", "needs_vision", "needs_browser", "confidence"} using
   llama-server's JSON-schema-constrained decoding, so the output is always valid JSON.
   Accuracy is reported without the 8 'ambiguous' prompts (no single right answer).
2. Persona: a few chat prompts answered "as Timmy (funny)". These are saved for a
   human to read. Funny can't be auto-graded honestly.

Usage (from timmy/core):  uv run python ../eval/router/bench_router.py [model ...]
Writes docs/measurements/<date>-router.{json,md}.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import statistics
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))
from timmy_core.config import REPO_ROOT, load_config  # noqa: E402
from timmy_core.models.llamacpp import LlamaRouterBackend  # noqa: E402

HERE = Path(__file__).parent
DEFAULT = ["lfm3-omni-2b-text", "qwen3.5-0.8b", "lfm3-1.7b"]

ROUTER_SYSTEM = """You are the request router for Timmy, a Mac assistant. Decide who handles the user's message.
route "chat": greetings, small talk, jokes, opinions, advice, explanations and how-to questions answerable from general knowledge, math.
route "tool": the user wants something DONE on the Mac or web (open, click, find, create, move, send, remind, play...), or needs LIVE or LOCAL information (files, screen, battery, current news, weather, prices, latest versions).
Rule of thumb: asking HOW to do something = chat; asking Timmy to DO it, or needing live/local info = tool.
needs_vision: answering requires looking at the screen or an attached image.
needs_browser: answering requires web search or browsing.
Reply with JSON only."""

SCHEMA = {"type": "object", "properties": {
    "route": {"type": "string", "enum": ["chat", "tool"]},
    "needs_vision": {"type": "boolean"}, "needs_browser": {"type": "boolean"},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["route", "needs_vision", "needs_browser", "confidence"], "additionalProperties": False}

PERSONA_SYSTEM = """You are Timmy, a small assistant living in the user's Mac menu bar. You're funny: quick, playful, a bit cheeky,
never mean. Keep replies short (1-3 sentences) unless asked for more. Be genuinely helpful first, funny second.
Never joke about safety, money or the user's private data."""
PERSONA_PROMPTS = ["hey timmy", "I'm so tired of debugging this", "what's a good name for a pet snail?",
                   "explain what RAM is like I'm 10", "you're kind of slow today huh"]


async def classify(be, cfg, model: str, text: str) -> tuple[dict | None, float]:
    m = cfg.model(model)
    body = {"messages": [{"role": "system", "content": ROUTER_SYSTEM}, {"role": "user", "content": text}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "route", "strict": True, "schema": SCHEMA}},
            "max_tokens": 80, "temperature": 0.0}
    if m.get("thinking", {}).get("supported"):
        body["chat_template_kwargs"] = {m["thinking"]["kwarg"]: False}
    t0 = time.monotonic()
    r = await be.chat(model, body)
    took = time.monotonic() - t0
    try:
        return json.loads(r["choices"][0]["message"]["content"]), took
    except (json.JSONDecodeError, KeyError, TypeError):
        return None, took


async def persona(be, cfg, model: str, text: str) -> tuple[str, float]:
    m = cfg.model(model)
    s = m["sampling"]["nothink"]
    body = {"messages": [{"role": "system", "content": PERSONA_SYSTEM}, {"role": "user", "content": text}],
            "max_tokens": 120, **s}
    if m.get("thinking", {}).get("supported"):
        body["chat_template_kwargs"] = {m["thinking"]["kwarg"]: False}
    t0 = time.monotonic()
    r = await be.chat(model, body)
    return r["choices"][0]["message"]["content"].strip(), time.monotonic() - t0


async def main() -> None:
    models = sys.argv[1:] or DEFAULT
    cfg = load_config()
    items = yaml.safe_load((HERE / "prompts.yaml").read_text())
    be = LlamaRouterBackend(cfg)
    results = {}
    try:
        for model in models:
            await be.load(model)
            print(f"→ {model}", flush=True)
            await classify(be, cfg, model, "hi")  # warm-up
            rows = []
            for it in items:
                pred, took = await classify(be, cfg, model, it["text"])
                rows.append({"id": it["id"], "route": it["route"], "category": it["category"],
                             "tricky": str(it.get("note", "")).startswith("TRICKY"),
                             "want_vision": it["needs_vision"], "want_browser": it["needs_browser"],
                             "pred": pred, "seconds": round(took, 3)})
            samples = [{"prompt": p, "reply": (rep := await persona(be, cfg, model, p))[0], "seconds": round(rep[1], 2)}
                       for p in PERSONA_PROMPTS]
            results[model] = {"rows": rows, "persona": samples}
            await be.unload(model)
    finally:
        await be.stop()
    report(results)


def report(results: dict) -> None:
    stamp = dt.date.today().isoformat()
    out = REPO_ROOT / "docs" / "measurements"
    (out / f"{stamp}-router.json").write_text(json.dumps(results, indent=2))
    lines = [f"# Router + chat model — {stamp}", "",
             "140 labelled prompts (`eval/router/prompts.yaml`); accuracy excludes the 8 `ambiguous` ones. "
             "JSON-schema constrained decoding, temperature 0, thinking off.", "",
             "| model | route acc | tricky (n=25) | chat→tool errors | tool→chat errors | vision flag acc | browser flag acc | invalid JSON | median latency |",
             "|---|---|---|---|---|---|---|---|---|"]
    for model, res in results.items():
        rows = [r for r in res["rows"] if r["category"] != "ambiguous"]
        ok = [r for r in rows if r["pred"] and r["pred"]["route"] == r["route"]]
        tricky = [r for r in rows if r["tricky"]]
        c2t = sum(1 for r in rows if r["pred"] and r["route"] == "chat" and r["pred"]["route"] == "tool")
        t2c = sum(1 for r in rows if r["pred"] and r["route"] == "tool" and r["pred"]["route"] == "chat")
        vis = sum(1 for r in rows if r["pred"] and r["pred"]["needs_vision"] == r["want_vision"])
        brw = sum(1 for r in rows if r["pred"] and r["pred"]["needs_browser"] == r["want_browser"])
        bad = sum(1 for r in res["rows"] if r["pred"] is None)
        med = statistics.median(r["seconds"] for r in res["rows"])
        n = len(rows)
        lines.append(f"| {model} | **{100 * len(ok) / n:.0f}%** | {100 * sum(1 for r in tricky if r in ok) / max(1, len(tricky)):.0f}% | "
                     f"{c2t} | {t2c} | {100 * vis / n:.0f}% | {100 * brw / n:.0f}% | {bad} | {med:.2f} s |")
    lines += ["", "*chat→tool* errors only waste compute (the tool model can still just answer). "
              "*tool→chat* errors are worse: Timmy would talk instead of doing the thing.", "",
              "## Persona samples (read these: is he funny?)", ""]
    for model, res in results.items():
        lines.append(f"**{model}**")
        for s in res["persona"]:
            lines.append(f"- *{s['prompt']}* → {s['reply']}  ({s['seconds']} s)")
        lines.append("")
    (out / f"{stamp}-router.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
