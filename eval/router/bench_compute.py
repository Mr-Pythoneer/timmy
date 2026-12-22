"""Phase 4 compute benchmark: does the router save compute versus "always use the tool model"?

Runs every request in compute_set.yaml through TimmySession twice:
  (a) router-on    — router.enabled true: rules, then the classifier, chat path or agent;
  (b) tool-always  — router.enabled false: every request goes to the agent (tool model).
Each mode starts with nothing loaded, so model loading is part of the cost; the report shows
averages with and without each mode's first request.

Per request: wall time, prompt/completion tokens and model calls (llama.cpp `usage`/`timings`,
via the session's MeteredBackend), models used and loaded, the manager's budgeted RAM (peak),
the route, and the answer. Quality: chat answers from both modes are put side by side for a
human to read, plus automatic flags (empty answer, agent stopped early).

Safety: the agent runs in DRY RUN in a workspace the runner creates at
~/timmy-sandbox/compute/ws (reads are real, changes are only described), tool categories are
capped to os/files/meta (no web, no UI input), every confirmation is denied, router and audit
logs go to ~/timmy-sandbox/compute/. Nothing outside ~/timmy-sandbox is written by the bench
itself (llama-server keeps its usual run files under ~/.timmy/run).

Usage (from timmy/core):
    uv run python ../eval/router/bench_compute.py                 # LIVE: loads the chat AND the 4B tool model
    uv run python ../eval/router/bench_compute.py --fake-backend  # no models: checks the plumbing
    [--limit N] [--modes router-on,tool-always] [--out DIR]
Live writes docs/measurements/<date>-compute.{json,md}; --fake-backend writes under
~/timmy-sandbox/compute/out/.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import shutil
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

HERE = Path(__file__).parent
REPO = HERE.parents[1]
SANDBOX = Path.home() / "timmy-sandbox" / "compute"
MODES = ("router-on", "tool-always")

WORKSPACE_FILES = {
    "todo.md": "# todo\n- [ ] finish cs201 lab 4 (due friday)\n- [ ] email prof about office hours\n"
               "- [ ] buy snail food\n- [ ] DEADLINE: physics problem set due tomorrow 9am\n- [ ] clean desk\n",
    "notes/lecture7.md": "# Lecture 7: hash maps\n\nA hash map stores key/value pairs in buckets chosen by a hash "
                         "function.\nCollisions are handled by chaining or open addressing.\n\nLoad factor = "
                         "entries / buckets; resize when it passes about 0.75.\nAverage lookup is O(1), worst "
                         "case O(n).\n\nThe midterm deadline is next Thursday.\n",
    "data/grades.csv": "name,grade\nava,88\nben,92\ncai,75\ndee,81\neli,94\n",
    "reports/q1.txt": "Q1 report\n" + "revenue up 4%\n" * 20,
    "reports/q2.txt": "Q2 report\n" + "revenue flat\n" * 60,
    "readme.txt": "This folder is Timmy's compute-bench workspace. Safe to delete.\n",
    "old/draft1.txt": "old draft\n",
    "old/draft2.txt": "older draft\n",
}
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def make_workspace(root: Path) -> Path:
    ws = root / "ws"
    if ws.exists():
        shutil.rmtree(ws)
    for rel, text in WORKSPACE_FILES.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (ws / "photos").mkdir(parents=True, exist_ok=True)
    for name in ("a.png", "b.png", "c.png"):
        (ws / "photos" / name).write_bytes(PNG)
    (ws / "photos" / "notes.txt").write_text("not a picture\n")
    return ws


def load_set(path: Path = HERE / "compute_set.yaml") -> list[dict]:
    return yaml.safe_load(path.read_text())


# ---------- fake backend (no models) ----------

class FakeLlama:
    """Stands in for LlamaRouterBackend: canned replies with llama.cpp-shaped usage/timings."""
    name = "fake"

    def __init__(self, kinds: dict[str, str]):
        self.kinds = kinds          # request text -> chat|tool (what the fake classifier answers)
        self._loaded: set[str] = set()
        self.running = False

    async def start(self): self.running = True
    async def stop(self): self.running = False; self._loaded.clear()
    async def load(self, model): self.running = True; self._loaded.add(model)
    async def unload(self, model): self._loaded.discard(model)
    async def loaded(self): return set(self._loaded)
    def model_footprint(self, model): return 0

    @staticmethod
    def _user(body: dict) -> str:
        return next((m["content"] for m in body["messages"][::-1] if m["role"] == "user"), "")

    def _reply(self, body: dict) -> tuple[dict, int, int]:
        prompt = sum(len(str(m.get("content", ""))) for m in body["messages"]) // 4 + \
            sum(len(json.dumps(t)) for t in body.get("tools") or []) // 4
        text = self._user(body)
        if body.get("response_format"):
            route = self.kinds.get(text, "tool")
            msg = {"content": json.dumps({"route": route, "needs_vision": False, "needs_browser": False,
                                          "confidence": 0.9})}
        elif body.get("tools"):
            msg = {"content": "", "tool_calls": [{"id": "f1", "type": "function", "function": {
                "name": "final_answer", "arguments": json.dumps({"summary": f"(fake) handled: {text[:60]}",
                                                                 "verified": ["fake"], "not_verified": []})}}]}
        else:
            msg = {"content": "[[DO]]" if self.kinds.get(text) == "tool" else f"(fake) chat reply to: {text[:60]}"}
        completion = max(1, len(msg.get("content") or "") // 4 + 20 * len(msg.get("tool_calls") or []))
        return {"role": "assistant", **msg}, prompt, completion

    async def chat(self, model, body):
        msg, p, c = self._reply(body)
        await asyncio.sleep(0)
        return {"choices": [{"message": msg}], "usage": {"prompt_tokens": p, "completion_tokens": c},
                "timings": {"prompt_n": p, "predicted_n": c, "prompt_ms": p * 0.5, "predicted_ms": c * 20.0}}

    async def chat_stream(self, model, body):
        msg, p, c = self._reply(body)
        for i in range(0, len(msg["content"]), 8):
            yield {"choices": [{"delta": {"content": msg["content"][i:i + 8]}}]}
        for i, tc in enumerate(msg.get("tool_calls") or []):
            yield {"choices": [{"delta": {"tool_calls": [{"index": i, **tc}]}}]}
        yield {"choices": [], "usage": {"prompt_tokens": p, "completion_tokens": c},
               "timings": {"prompt_n": p, "predicted_n": c}}


# ---------- running ----------

async def run_mode(mode: str, items: list[dict], *, fake: bool, root: Path, log=print) -> list[dict]:
    from timmy_core.config import load_config
    from timmy_core.models.manager import ModelManager
    from timmy_core.router import Router
    from timmy_core.safety.audit import AuditLog
    from timmy_core.safety.confirm import ScriptedBroker, ScriptedTakeoverBroker
    from timmy_core.safety.policy import Policy
    from timmy_core.session import MeteredBackend, TimmySession

    cfg = load_config(overrides={"router": {"enabled": mode == "router-on"}})
    ws = make_workspace(root)
    if fake:
        backend: Any = FakeLlama({it["text"]: it["kind"] for it in items})
        manager = ModelManager(cfg, MeteredBackend(backend), available_fn=lambda: 64 * 10**9,
                               throttle_fn=lambda: {})
    else:
        from timmy_core.models.llamacpp import LlamaRouterBackend
        backend = LlamaRouterBackend(cfg, log_path=root / "llama-server.log")
        manager = ModelManager(cfg, MeteredBackend(backend))
    metered = manager.backend
    audit = AuditLog(root / "audit")
    router = Router(cfg, manager, metered, audit=audit, log_path=root / f"router-{mode}.jsonl")
    events: list = []
    session = TimmySession(cfg, broker=ScriptedBroker(default=False), takeover_broker=ScriptedTakeoverBroker(False),
                           on_event=events.append, workspace=ws, dry_run=True, backend=metered, manager=manager,
                           router=router, audit=audit, policy=Policy(cfg, workspace=ws), use_bridge=False,
                           allow_categories={"os", "files", "meta"}, step_budget=12, time_budget_s=180)
    rows = []
    try:
        for i, it in enumerate(items):
            events.clear()
            t0 = time.monotonic()
            try:
                reply = await session.handle(it["text"])
                err = None
            except Exception as e:   # one bad request must not sink the run
                reply, err = None, repr(e)[:300]
            wall = (time.monotonic() - t0) * 1000
            m = (reply.extra.get("metrics") if reply else None) or {}
            fa = reply.final if reply else None
            rows.append({
                "id": it["id"], "kind": it["kind"], "mode": mode, "first": i == 0,
                "route": reply.route.route if reply and reply.route else None,
                "route_source": reply.route.source if reply and reply.route else None,
                "handoff": bool(reply and reply.extra.get("handoff")),
                "escalation_events": sum(1 for e in events if e.kind == "escalation"),
                "wall_ms": round(m.get("wall_ms", wall), 1), "model_calls": m.get("model_calls", 0),
                "prompt_tokens": m.get("prompt_tokens", 0), "completion_tokens": m.get("completion_tokens", 0),
                "cached_tokens": m.get("cached_tokens", 0), "models_used": m.get("models_used", []),
                "models_loaded": m.get("models_loaded", []), "loaded_after": m.get("loaded_after", []),
                "peak_budget_bytes": m.get("peak_budget_bytes"), "steps": fa.steps if fa else 0,
                "stopped": fa.stopped if fa else None, "answer": (reply.text if reply else "")[:400], "error": err})
            log(f"  {mode} {it['id']} {rows[-1]['route']}{'(handoff)' if rows[-1]['handoff'] else ''} "
                f"{rows[-1]['wall_ms'] / 1000:.1f}s {rows[-1]['prompt_tokens']}+{rows[-1]['completion_tokens']} tok")
    finally:
        await session.close()
    return rows


# ---------- summary + report ----------

def _mean(xs: list[float]) -> float | None:
    return round(statistics.mean(xs), 1) if xs else None


def summarize(rows: list[dict]) -> dict:
    out: dict[str, Any] = {}
    for mode in MODES:
        mr = [r for r in rows if r["mode"] == mode]
        if not mr:
            continue
        s: dict[str, Any] = {"n": len(mr)}
        for label, sel in (("all", mr), ("steady", [r for r in mr if not r["first"]]),
                           ("chat", [r for r in mr if r["kind"] == "chat"]),
                           ("tool", [r for r in mr if r["kind"] == "tool"])):
            s[label] = {"wall_ms": _mean([r["wall_ms"] for r in sel]),
                        "prompt_tokens": _mean([r["prompt_tokens"] for r in sel]),
                        "completion_tokens": _mean([r["completion_tokens"] for r in sel]),
                        "total_tokens": _mean([r["prompt_tokens"] + r["completion_tokens"] for r in sel]),
                        "model_calls": _mean([r["model_calls"] for r in sel])}
        peaks = [r["peak_budget_bytes"] for r in mr if r["peak_budget_bytes"]]
        s["peak_budget_gb"] = round(max(peaks) / 1e9, 2) if peaks else None
        s["models_loaded"] = sorted({m for r in mr for m in r["models_loaded"]})
        s["routed_chat"] = sum(1 for r in mr if r["route"] == "chat" and not r["handoff"])
        s["handoffs"] = sum(1 for r in mr if r["handoff"])
        s["route_errors"] = {"tool_to_chat": [r["id"] for r in mr if r["kind"] == "tool" and r["route"] == "chat"
                                              and not r["handoff"]],
                             "chat_to_tool": [r["id"] for r in mr if r["kind"] == "chat" and r["route"] == "tool"]}
        s["stopped_early"] = [r["id"] for r in mr if r["stopped"]]
        s["errors"] = [r["id"] for r in mr if r["error"]]
        s["empty_answers"] = [r["id"] for r in mr if not (r["answer"] or "").strip()]
        out[mode] = s
    if all(m in out for m in MODES):
        on, off = out["router-on"], out["tool-always"]
        out["delta"] = {k: (None if not off["all"][k] else round(100 * (on["all"][k] - off["all"][k]) / off["all"][k], 1))
                        for k in ("wall_ms", "total_tokens", "model_calls")}
        out["delta_steady"] = {k: (None if not off["steady"][k] else
                                   round(100 * (on["steady"][k] - off["steady"][k]) / off["steady"][k], 1))
                               for k in ("wall_ms", "total_tokens", "model_calls")}
    return out


def render_md(summary: dict, rows: list[dict], items: list[dict], meta: dict) -> str:
    L = [f"# Compute per request — {meta['date']}", "",
         f"{len(items)} requests (`eval/router/compute_set.yaml`: {sum(1 for i in items if i['kind'] == 'chat')} chat, "
         f"{sum(1 for i in items if i['kind'] == 'tool')} tool) through `TimmySession`, "
         f"mode **{meta['backend']}**. Agent in dry run, workspace `~/timmy-sandbox/compute/ws`, categories "
         "os/files/meta, confirmations denied. Each mode starts with nothing loaded.", ""]
    if meta["backend"] != "live":
        L += ["> **FAKE BACKEND: these numbers only show the plumbing works. They measure nothing.**", ""]
    L += ["| mode | mean wall | mean tokens (prompt+completion) | model calls | steady wall | steady tokens | "
          "peak budgeted RAM | models loaded | routed to chat | hand-offs |", "|---|---|---|---|---|---|---|---|---|---|"]
    for mode in MODES:
        s = summary.get(mode)
        if not s:
            continue
        a, st = s["all"], s["steady"]
        L.append(f"| {mode} | {a['wall_ms']} ms | {a['total_tokens']} ({a['prompt_tokens']}+{a['completion_tokens']}) | "
                 f"{a['model_calls']} | {st['wall_ms']} ms | {st['total_tokens']} | {s['peak_budget_gb']} GB | "
                 f"{', '.join(s['models_loaded'])} | {s['routed_chat']} | {s['handoffs']} |")
    if "delta" in summary:
        d, ds = summary["delta"], summary["delta_steady"]
        L += ["", f"Router on vs tool-always: wall time {d['wall_ms']:+}%, tokens {d['total_tokens']:+}%, "
              f"model calls {d['model_calls']:+}% (without each mode's first request: wall {ds['wall_ms']:+}%, "
              f"tokens {ds['total_tokens']:+}%)."]
    L += ["", "## By kind", "", "| mode | kind | mean wall | mean tokens | model calls |", "|---|---|---|---|---|"]
    for mode in MODES:
        s = summary.get(mode)
        for kind in ("chat", "tool"):
            if s:
                k = s[kind]
                L.append(f"| {mode} | {kind} | {k['wall_ms']} ms | {k['total_tokens']} | {k['model_calls']} |")
    L += ["", "## Routing and failures", ""]
    for mode in MODES:
        s = summary.get(mode)
        if s and mode == "tool-always":
            L.append(f"- {mode}: every request goes to the agent by design; stopped early {s['stopped_early'] or 'none'}, "
                     f"errors {s['errors'] or 'none'}, empty answers {s['empty_answers'] or 'none'}")
        elif s:
            L.append(f"- {mode}: tool→chat {s['route_errors']['tool_to_chat'] or 'none'}, chat→tool "
                     f"{len(s['route_errors']['chat_to_tool'])}, stopped early {s['stopped_early'] or 'none'}, "
                     f"errors {s['errors'] or 'none'}, empty answers {s['empty_answers'] or 'none'}")
    L += ["", "## Chat answers side by side (judge: did any get worse?)", "",
          "| id | request | router-on | tool-always |", "|---|---|---|---|"]
    by = {(r["mode"], r["id"]): r for r in rows}
    for it in items:
        if it["kind"] != "chat":
            continue
        cell = lambda m: ((by.get((m, it["id"])) or {}).get("answer") or "—").replace("|", "\\|").replace("\n", " ")[:180]
        L.append(f"| {it['id']} | {it['text']} | {cell('router-on')} | {cell('tool-always')} |")
    L += ["", meta.get("note", ""), ""]
    return "\n".join(L) + "\n"


async def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake-backend", action="store_true", help="no models: canned replies (plumbing check)")
    ap.add_argument("--modes", default=",".join(MODES))
    ap.add_argument("--limit", type=int, default=0, help="only the first N chat and N tool requests")
    ap.add_argument("--out", help="output directory")
    ap.add_argument("--sandbox", default=str(SANDBOX), help="must be inside ~/timmy-sandbox")
    args = ap.parse_args(argv)
    root = Path(args.sandbox).expanduser().resolve()
    if not root.is_relative_to((Path.home() / "timmy-sandbox").resolve()):
        raise SystemExit(f"--sandbox must be inside ~/timmy-sandbox, not {root}")
    root.mkdir(parents=True, exist_ok=True)
    items = load_set()
    if args.limit:
        items = [i for i in items if i["kind"] == "chat"][: args.limit] + \
                [i for i in items if i["kind"] == "tool"][: args.limit]
    rows: list[dict] = []
    for mode in args.modes.split(","):
        print(f"→ {mode}", flush=True)
        rows += await run_mode(mode, items, fake=args.fake_backend, root=root)
    summary = summarize(rows)
    meta = {"date": dt.date.today().isoformat(), "backend": "fake" if args.fake_backend else "live",
            "note": "Tokens come from llama.cpp `usage` (falling back to `timings`). Budgeted RAM is the "
                    "ModelManager's estimate of everything loaded at the time of each model call."}
    out = Path(args.out).expanduser() if args.out else (root / "out" if args.fake_backend else REPO / "docs" / "measurements")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{meta['date']}-compute.json").write_text(json.dumps({"meta": meta, "summary": summary, "rows": rows},
                                                                 indent=1, ensure_ascii=False))
    md = render_md(summary, rows, items, meta)
    (out / f"{meta['date']}-compute.md").write_text(md)
    print(md)
    return summary


if __name__ == "__main__":
    asyncio.run(main())
