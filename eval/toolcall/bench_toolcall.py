"""Phase 1 benchmark: can the model call tools correctly?

Each case in cases.yaml is a user request (sometimes with earlier tool calls and results).
We send it with the tool list through llama-server's OpenAI API and check the
returned tool calls automatically. No model judges another model.

Usage (from timmy/core):
    uv run python ../eval/toolcall/bench_toolcall.py                       # default configs
    uv run python ../eval/toolcall/bench_toolcall.py qwen3.5-4b-text:off lfm3-1.7b:on --repeats 1
Config = <catalog model>:<off|on>, where on/off is thinking.
Writes docs/measurements/<date>-toolcall.{json,md}.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))
from timmy_core.config import REPO_ROOT, load_config  # noqa: E402
from timmy_core.models.llamacpp import LlamaRouterBackend  # noqa: E402
from timmy_core.models.mlx import MLXBackend  # noqa: E402

HERE = Path(__file__).parent
DEFAULT = ["qwen3.5-4b-text:off", "qwen3.5-4b-text:on", "lfm3-1.7b:off", "lfm3-1.7b:on", "qwen3.5-0.8b:off"]

SYSTEM = """You are Timmy, an assistant that can control the user's Mac with tools.
Facts: macOS 26 on a MacBook Air. Home folder: /Users/skyler. Workspace folder: /Users/skyler/timmy-workspace (also written ~/timmy-workspace). Now: Sunday 2026-12-20 19:30 local time (EST).
Rules:
- If the request needs an action, or information from this Mac or the web, call a tool.
- If you can answer from general knowledge or from results you already have, answer directly without tools.
- When several calls don't depend on each other, make them all in the same turn.
- Use absolute paths. Use ISO 8601 for dates and times."""


def match_value(want, got) -> bool:
    if want == "*":
        return got is not None
    if got is None:
        return False
    g = got if isinstance(got, str) else json.dumps(got)
    if isinstance(want, str) and want.startswith("re:"):
        g = g.replace("~/", "/Users/skyler/")
        return re.search(want[3:], g) is not None
    if isinstance(want, str) and want.startswith("~"):
        return want[1:].lower() in g.lower()
    return str(want).lower() == g.lower()


def match_call(want: dict, got: dict) -> bool:
    return want["name"] == got["name"] and all(match_value(v, got["args"].get(k)) for k, v in want.get("args", {}).items())


def score(expect, calls: list[dict]) -> tuple[bool, str]:
    if expect == "none":
        return (not calls, "expected no call" if calls else "")
    if isinstance(expect, dict):  # {or_none, any_of}
        if not calls:
            return (bool(expect.get("or_none")), "" if expect.get("or_none") else "expected a call")
        ok = len(calls) == 1 and any(match_call(w, calls[0]) for w in expect["any_of"])
        return (ok, "" if ok else "call not among acceptable ones")
    # list of required calls, order-free, no extras
    remaining = list(calls)
    for w in expect:
        hit = next((c for c in remaining if match_call(w, c)), None)
        if not hit:
            return (False, f"missing {w['name']}({w.get('args')})")
        remaining.remove(hit)
    return (not remaining, f"extra calls {[c['name'] for c in remaining]}" if remaining else "")


def build_messages(case: dict) -> list[dict]:
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": case["prompt"]}]
    for i, step in enumerate(case.get("history", [])):
        cid = f"call_{i}"
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": step["call"]["name"], "arguments": json.dumps(step["call"]["args"])}}]})
        msgs.append({"role": "tool", "tool_call_id": cid, "content": step["result"]})
    return msgs


async def run_case(be, cfg, model: str, thinking: bool, case: dict, tools: list, seed: int) -> dict:
    m = cfg.model(model)
    s = m["sampling"]
    body = {"messages": build_messages(case), "tools": tools, "parallel_tool_calls": True,
            "max_tokens": 4096 if thinking else 768, "seed": seed, **(s.get("think" if thinking else "nothink") or s["nothink"])}
    if m.get("thinking", {}).get("supported"):
        body["chat_template_kwargs"] = {m["thinking"]["kwarg"]: thinking}
    t0 = time.monotonic()
    err = None
    try:
        r = await be.chat(model, body)
    except Exception as e:  # count server errors as failures, keep going
        r, err = {}, repr(e)
    dt_s = time.monotonic() - t0
    msg = (r.get("choices") or [{}])[0].get("message", {})
    calls, bad_json = [], 0
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function", {})
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args, bad_json = {}, bad_json + 1
        calls.append({"name": fn.get("name"), "args": args})
    content, reasoning = msg.get("content") or "", msg.get("reasoning_content") or ""
    leaked = not calls and ("<tool_call>" in content or "<tool_call>" in reasoning or "<function=" in content + reasoning)
    ok, why = score(case["expect"], calls)
    if not ok and not calls and case["expect"] != "none" and not content.strip() and not err:
        why = (why + "; empty reply").strip("; ")
    return {"id": case["id"], "cat": case["cat"], "ok": ok, "why": why if not err else err, "seconds": round(dt_s, 2),
            "completion_tokens": (r.get("usage") or {}).get("completion_tokens"), "calls": calls,
            "content": content[:300], "reasoning_chars": len(reasoning), "leaked_call": leaked, "bad_json": bad_json}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("configs", nargs="*", default=DEFAULT)
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--only", default="", help="comma list of case ids")
    ap.add_argument("--backend", choices=["llama", "mlx"], default="llama")
    ap.add_argument("--tag", default="", help="suffix for the report file name")
    ap.add_argument("--rescore", help="re-check a saved results JSON against the current cases.yaml (no model runs)")
    args = ap.parse_args()

    cfg = load_config()
    data = yaml.safe_load((HERE / "cases.yaml").read_text())
    if args.rescore:
        by_id = {c["id"]: c for c in data["cases"]}
        saved = json.loads(Path(args.rescore).read_text())
        for r in saved:
            r["ok"], r["why"] = score(by_id[r["id"]]["expect"], r["calls"])
        write_report(saved, args.tag)
        return
    tools = [{"type": "function", "function": t} for t in data["tools"]]
    cases = [c for c in data["cases"] if not args.only or c["id"] in args.only.split(",")]
    be = MLXBackend(cfg) if args.backend == "mlx" else LlamaRouterBackend(cfg)
    results = []
    try:
        for conf in args.configs:
            model, mode = conf.split(":")
            thinking = mode == "on"
            reps = 1 if thinking else args.repeats
            await be.load(model)
            print(f"→ {conf} ({len(cases)} cases × {reps})", flush=True)
            for rep in range(reps):
                for case in cases:
                    res = await run_case(be, cfg, model, thinking, case, tools, seed=42 + rep)
                    res.update(config=conf + ("@mlx" if args.backend == "mlx" else ""), rep=rep)
                    results.append(res)
                    print(f"  {'✓' if res['ok'] else '✗'} {case['id']} {res['seconds']}s {res['why']}", flush=True)
            await be.unload(model)
    finally:
        await be.stop()
    write_report(results, args.tag)


def write_report(results: list[dict], tag: str = "") -> None:
    stamp = dt.date.today().isoformat()
    out = REPO_ROOT / "docs" / "measurements"
    out.mkdir(parents=True, exist_ok=True)
    stamp = stamp + (f"-{tag}" if tag else "")
    (out / f"{stamp}-toolcall.json").write_text(json.dumps(results, indent=2))
    by = defaultdict(list)
    for r in results:
        by[r["config"]].append(r)
    cats = ["simple", "parallel", "sequential", "no_tool", "edge"]
    lines = [f"# Tool calling — {stamp}", "",
             "39 cases (`eval/toolcall/cases.yaml`), automatic checks, llama.cpp 1.1.1 router with q8 KV (configs marked @mlx: mlx-vlm 0.8.5 server, 8-bit KV). "
             "Thinking-off configs run each case twice (seeds 42, 43); thinking-on once.", "",
             "| config | overall | " + " | ".join(cats) + " | median s/case | leaked calls | bad JSON |",
             "|---|---|" + "---|" * len(cats) + "---|---|---|"]
    for conf, rs in by.items():
        def pct(sub):
            return f"{100 * sum(r['ok'] for r in sub) / len(sub):.0f}%" if sub else "—"
        secs = sorted(r["seconds"] for r in rs)
        lines.append(f"| {conf} | **{pct(rs)}** | " + " | ".join(pct([r for r in rs if r['cat'] == c]) for c in cats)
                     + f" | {secs[len(secs) // 2]} | {sum(r['leaked_call'] for r in rs)} | {sum(r['bad_json'] for r in rs)} |")
    lines += ["", "## Failures", ""]
    for conf, rs in by.items():
        fails = [r for r in rs if not r["ok"]]
        lines.append(f"**{conf}** ({len(fails)}):")
        for r in fails:
            got = ", ".join(f"{c['name']}({json.dumps(c['args'])[:80]})" for c in r["calls"]) or f"text: {r['content'][:80]!r}"
            lines.append(f"- {r['id']} (rep {r['rep']}): {r['why']} — got {got}")
        lines.append("")
    (out / f"{stamp}-toolcall.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:12]))


if __name__ == "__main__":
    asyncio.run(main())
