"""`timmy-core` command line.

    uv run timmy-core models list
    uv run timmy-core models demo            # lazy load -> answer -> RAM -> unload -> router stops
    uv run timmy-core ask chat "hi timmy"     # one question to a role's model
    uv run timmy-core run "tidy my Downloads" [--dry-run] [--yes-tier2] [--workspace PATH] [--think]
    uv run timmy-core ask-timmy "hey timmy" [--router on|off] [--voice] [--image PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import textwrap
import time
import uuid
from pathlib import Path

from .config import load_config
from .models.llamacpp import LlamaRouterBackend
from .models.manager import ModelManager
from .models.memory import foreign_llm_footprint, gb, system_available


def _sampling(cfg, model: str, thinking: bool) -> dict:
    s = cfg.model(model)["sampling"]
    return dict(s.get("think" if thinking else "nothink") or s["nothink"])


def chat_body(cfg, model: str, messages: list[dict], thinking: bool = False, **extra) -> dict:
    body = {"messages": messages, **_sampling(cfg, model, thinking), **extra}
    think = cfg.model(model).get("thinking", {})
    if think.get("supported"):
        body["chat_template_kwargs"] = {think["kwarg"]: thinking}
    return body


async def cmd_list(cfg) -> None:
    for name, m in cfg.catalog["models"].items():
        f = cfg.models_root / m["file"]
        print(f"{'✔' if f.exists() else '✗'} {name:20s} {m['license']:24s} {m.get('mmproj') and 'vision' or ''}")


async def cmd_ask(cfg, role: str, text: str, thinking: bool) -> None:
    be = LlamaRouterBackend(cfg)
    mgr = ModelManager(cfg, be)
    try:
        t0 = time.monotonic()
        model = await mgr.ensure(role)
        t1 = time.monotonic()
        async with mgr.use(model):
            r = await be.chat(model, chat_body(cfg, model, [{"role": "user", "content": text}], thinking, max_tokens=512))
        msg = r["choices"][0]["message"]
        if msg.get("reasoning_content"):
            print(f"[thinking] {msg['reasoning_content'][:400]}…\n")
        print(msg.get("content"))
        print(f"\n[{model}: load {t1 - t0:.1f}s, footprint {gb(be.model_footprint(model))}, "
              f"timings {json.dumps(r.get('timings', {}))[:200]}]")
    finally:
        await mgr.shutdown()


async def cmd_demo(cfg) -> None:
    print(f"macOS available: {gb(system_available())}; other local LLM apps: "
          f"{ {k: gb(v) for k, v in foreign_llm_footprint().items()} or 'none holding >50 MB'}")
    be = LlamaRouterBackend(cfg)
    mgr = ModelManager(cfg, be)
    try:
        print("1) nothing running yet:", "router up" if be.running else "router down")
        model = await mgr.ensure("chat")
        print(f"2) chat role -> loaded {model}; router {gb(be.router_footprint())}, worker {gb(be.model_footprint(model))}")
        r = await be.chat(model, chat_body(cfg, model, [{"role": "user", "content": "Say hi in five words."}], max_tokens=32))
        print("3) answer:", r["choices"][0]["message"]["content"].strip())
        print("4) status:", json.dumps(mgr.status(), indent=2))
        await mgr._unload(model, reason="demo")
        await be.stop()
        print("5) unloaded + router stopped:", "router up" if be.running else "router down")
        print("events:", json.dumps(mgr.events, indent=2))
    finally:
        await mgr.shutdown()


# ---------- `run`: the agent loop ----------

def _construct(cls, cfg, **kw):
    """Build a safety/bridge object whatever its exact constructor (the contract leaves some open)."""
    params = inspect.signature(cls).parameters
    if "cfg" in params:
        kw["cfg"] = cfg
    return cls(**{k: v for k, v in kw.items() if k in params or any(p.kind == p.VAR_KEYWORD for p in params.values())})


def _short(v, n: int = 70) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def print_event(ev) -> None:
    d, k = ev.data, ev.kind
    if k == "plan":
        lines = d["text"].splitlines()
        out = "[plan] " + "\n       ".join(l for l in lines if l.strip())
    elif k == "thinking":
        out = "[think] " + _short(d.get("text", ""), 160)
    elif k == "tool_call":
        args = " ".join(f"{a}={_short(v, 50)}" for a, v in (d.get("args") or {}).items())
        out = f"[call] {d['tool']} {args}"
    elif k == "decision":
        out = f"  [policy] {d['action']} (tier {d['tier']}, {d.get('rule') or '-'}) {_short(d.get('reason', ''), 90)}"
    elif k == "confirm":
        out = f"  [you] {'approved' if d['approved'] else 'declined'}"
    elif k == "tool_result":
        out = f"  [{'ok' if d.get('ok') else 'FAILED'}] {_short(d.get('output', ''), 110)}"
    elif k == "needs_user":
        out = f"  [needs you] {d.get('reason', '')} {d.get('url', '')}".rstrip()
    elif k == "takeover":
        out = f"  [you] {'handed the browser back' if d.get('handed_back') else 'stopped the hand-over'}"
    elif k == "injection_flag":
        out = f"  [WARNING] text from {d.get('source')} looks like an injection attempt: {d.get('matches')}"
    elif k == "budget":
        out = f"[budget] {d.get('which')}: {d.get('detail')}"
    elif k == "error":
        out = f"[error] {d.get('where', '')}: {_short(d.get('error', ''), 160)}"
    elif k == "final":
        return  # printed to stdout by cmd_run
    else:
        out = f"[{k}] {_short(d, 160)}"
    print(out, file=sys.stderr, flush=True)


def format_final(fa) -> str:
    out = [textwrap.fill(fa.summary, 100)]
    if fa.verified:
        out.append("Verified:\n" + "\n".join(f"  - {v}" for v in fa.verified))
    if fa.not_verified:
        out.append("Not verified:\n" + "\n".join(f"  - {v}" for v in fa.not_verified))
    if fa.needs_user:
        out.append(f"Needs you: {fa.needs_user}")
    out.append(f"({fa.steps} step{'s' if fa.steps != 1 else ''}" + (f", stopped: {fa.stopped})" if fa.stopped else ")"))
    return "\n".join(out)


async def cmd_run(cfg, args) -> int:
    from .agent import Agent, pick_categories
    from .agent import loop as agent_loop
    if agent_loop.SAFETY_IMPORT_ERROR:
        print(f"timmy-core run: the safety module isn't importable ({agent_loop.SAFETY_IMPORT_ERROR}); refusing to run.",
              file=sys.stderr)
        return 2
    try:
        from .safety.audit import AuditLog
        from .safety.confirm import TerminalBroker, TerminalTakeoverBroker
        from .safety.policy import Policy
        from .tools.base import ToolContext
    except Exception as e:
        print(f"timmy-core run: safety/tools modules aren't ready: {e!r}", file=sys.stderr)
        return 2

    workspace = Path(args.workspace or cfg.data["paths"]["workspace"]).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    policy = _construct(Policy, cfg, trust_mode=True if args.yes_tier2 else None, workspace=workspace)
    audit = AuditLog()
    broker = _construct(TerminalBroker, cfg, timeout_s=float(cfg.data["safety"].get("confirm_timeout_sec", 20)))
    session = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    categories = {"os", "files", "ui", "web", "meta"}
    takeover = _construct(TerminalTakeoverBroker, cfg)   # login / CAPTCHA pages: hand the browser to you

    bridge = None
    if "ui" in pick_categories(args.request, categories):
        try:
            from .bridge.client import BridgeClient
            bridge = _construct(BridgeClient, cfg)
            r = bridge.ensure_running()
            if inspect.isawaitable(r):
                await r
        except Exception as e:  # UI tools then report "bridge not running" themselves
            print(f"[bridge] not available ({_short(repr(e), 120)}); UI tools will fail", file=sys.stderr)
            bridge = None

    ctx = ToolContext(cfg=cfg, policy=policy, audit=audit, workspace=workspace, dry_run=args.dry_run,
                      bridge=bridge, session=session)
    be = LlamaRouterBackend(cfg)
    mgr = ModelManager(cfg, be)
    agent = Agent(cfg, be, mgr, policy=policy, audit=audit, broker=broker, workspace=workspace, dry_run=args.dry_run,
                  on_event=print_event, categories=categories, step_budget=args.steps, time_budget_s=args.time,
                  thinking=args.think, tool_ctx=ctx, bridge=bridge, session=session, takeover_broker=takeover)
    print(f"[timmy] session {session}, workspace {workspace}{', DRY RUN' if args.dry_run else ''}", file=sys.stderr)
    t0 = time.monotonic()
    try:
        fa = await agent.run(args.request)
    finally:
        await mgr.shutdown()
        close = getattr(bridge, "close", None)
        if close:
            r = close()
            if inspect.isawaitable(r):
                await r
    print(f"[timmy] {time.monotonic() - t0:.1f} s", file=sys.stderr)
    print(format_final(fa))
    return 0 if fa.stopped is None else 1


async def cmd_ask_timmy(cfg, args) -> int:
    """One request through the front door (router -> chat or agent), like the app will do it."""
    from .agent import loop as agent_loop
    if agent_loop.SAFETY_IMPORT_ERROR:
        print(f"timmy-core ask-timmy: the safety module isn't importable ({agent_loop.SAFETY_IMPORT_ERROR})",
              file=sys.stderr)
        return 2
    from .safety.confirm import TerminalBroker, TerminalTakeoverBroker
    from .safety.policy import Policy
    from .session import TimmySession
    workspace = Path(args.workspace or cfg.data["paths"]["workspace"]).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    policy = _construct(Policy, cfg, trust_mode=True if args.yes_tier2 else None, workspace=workspace)
    broker = _construct(TerminalBroker, cfg, timeout_s=float(cfg.data["safety"].get("confirm_timeout_sec", 20)))
    streamed = []

    def on_event(ev) -> None:
        if ev.kind == "chat_token":
            streamed.append(ev.data["text"])
            print(ev.data["text"], end="", flush=True)
        elif ev.kind == "route":
            d = ev.data
            print(f"[route] {d['route']} via {d['source']} ({d['confidence']:.2f}, {d['ms']:.0f} ms): "
                  f"{_short(d['reason'], 100)}  cats={','.join(d['categories']) or '-'}", file=sys.stderr, flush=True)
        elif ev.kind == "escalation":
            print(f"[escalation] {_short(ev.data, 160)}", file=sys.stderr, flush=True)
        else:
            print_event(ev)

    session = TimmySession(cfg, broker=broker, takeover_broker=_construct(TerminalTakeoverBroker, cfg),
                           on_event=on_event, workspace=workspace, dry_run=args.dry_run, policy=policy,
                           step_budget=args.steps, time_budget_s=args.time)
    try:
        reply = await session.handle(args.text, modality="voice" if args.voice else "text",
                                     image=Path(args.image) if args.image else None)
    finally:
        await session.close()
    if reply.final is not None:
        print(format_final(reply.final))
    elif streamed:
        print()
    else:
        print(reply.text)
    m = reply.extra.get("metrics", {})
    print(f"[timmy] {reply.route.route if reply.route else '-'}{' (hand-off)' if reply.extra.get('handoff') else ''}"
          f", {m.get('wall_ms', 0) / 1000:.1f} s, {m.get('prompt_tokens', 0)}+{m.get('completion_tokens', 0)} tokens, "
          f"models {','.join(m.get('models_used', [])) or '-'}{', spoken' if reply.spoken else ''}", file=sys.stderr)
    return 0 if reply.final is None or reply.final.stopped is None else 1


def main() -> None:
    ap = argparse.ArgumentParser(prog="timmy-core")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("models")
    m.add_argument("action", choices=["list", "demo"])
    a = sub.add_parser("ask")
    a.add_argument("role")
    a.add_argument("text")
    a.add_argument("--think", action="store_true")
    r = sub.add_parser("run", help="run the agent on one request")
    r.add_argument("request")
    r.add_argument("--dry-run", action="store_true", help="tools describe what they would do and do nothing")
    r.add_argument("--yes-tier2", action="store_true", help="trust mode: allow Tier 2 without asking")
    r.add_argument("--workspace", help="the agent's own folder (default: paths.workspace)")
    r.add_argument("--think", action="store_true", help="thinking on for every turn")
    r.add_argument("--steps", type=int, default=25, help="step budget")
    r.add_argument("--time", type=float, default=300, help="time budget in seconds")
    t = sub.add_parser("ask-timmy", help="one request through the router and the session (chat or agent)")
    t.add_argument("text")
    t.add_argument("--router", choices=["on", "off", "config"], default="config",
                   help="force the router on/off for this request (default: router.enabled from config)")
    t.add_argument("--voice", action="store_true", help="treat as a spoken request (reply marked spoken)")
    t.add_argument("--image", help="attach an image file")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--yes-tier2", action="store_true")
    t.add_argument("--workspace")
    t.add_argument("--steps", type=int, default=25)
    t.add_argument("--time", type=float, default=300)
    args = ap.parse_args()
    if args.cmd == "ask-timmy" and args.router != "config":
        cfg = load_config(overrides={"router": {"enabled": args.router == "on"}})
    else:
        cfg = load_config()
    if args.cmd == "models":
        asyncio.run(cmd_list(cfg) if args.action == "list" else cmd_demo(cfg))
    elif args.cmd == "run":
        sys.exit(asyncio.run(cmd_run(cfg, args)))
    elif args.cmd == "ask-timmy":
        sys.exit(asyncio.run(cmd_ask_timmy(cfg, args)))
    else:
        asyncio.run(cmd_ask(cfg, args.role, args.text, args.think))


if __name__ == "__main__":
    main()
