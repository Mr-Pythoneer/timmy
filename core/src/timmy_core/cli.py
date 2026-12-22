"""`timmy-core` command line.

    uv run timmy-core models list
    uv run timmy-core models demo            # lazy load -> answer -> RAM -> unload -> router stops
    uv run timmy-core ask chat "hi timmy"     # one question to a role's model
    uv run timmy-core run "tidy my Downloads" [--dry-run] [--yes-tier2] [--workspace PATH] [--think]
    uv run timmy-core serve [--socket PATH] [--idle-exit S] [--dry-run]   # IPC front door (docs/ipc.md)
    uv run timmy-core client "what's my battery at?" [--json] [--yes]     # or --status / --stop / --ping
    uv run timmy-core ask-timmy "hey timmy" [--router on|off] [--voice] [--image PATH] [--dry-run]
"""
from __future__ import annotations

import os

import argparse
import asyncio
import contextlib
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
    elif k in ("final", "answer_token", "answer_reset"):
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


# ---------- `serve` / `client`: the IPC front door (docs/ipc.md) ----------

def _ipc_socket(cfg, override: str | None) -> Path:
    from .ipc.server import DEFAULT_SOCKET
    return Path(override or (cfg.data.get("ipc") or {}).get("socket") or DEFAULT_SOCKET).expanduser()


async def cmd_serve(cfg, args) -> int:
    import logging
    from .ipc.server import DEFAULT_IDLE_EXIT_S, IpcError, IpcServer
    from .habits import Habits
    from .recovery import SessionStore, reap_orphans
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        from .session import TimmySession
    except ImportError as e:
        print(f"timmy-core serve: the session module isn't available yet ({e}); nothing to serve.", file=sys.stderr)
        return 2
    ipc_cfg = cfg.data.get("ipc") or {}
    idle = args.idle_exit if args.idle_exit is not None else float(ipc_cfg.get("idle_exit_s", DEFAULT_IDLE_EXIT_S))
    workspace = Path(args.workspace).expanduser().resolve() if args.workspace else None

    def factory(broker, takeover_broker, on_event):
        kw = {"broker": broker, "takeover_broker": takeover_broker, "on_event": on_event, "dry_run": args.dry_run}
        if workspace is not None:
            kw["workspace"] = workspace
        if not args.socket:     # the app's own core; a test core on another socket must not touch the user's conversation
            kw["store"] = SessionStore(cfg.state_dir / "session.json")
            if (cfg.data.get("quick_answers") or {}).get("learn", True) is not False:
                kw["habits"] = Habits(cfg.state_dir / "quick-answers.json")
        return TimmySession(cfg, **kw)

    if not args.socket:                                     # only you may even list what's in Timmy's folder
        with contextlib.suppress(OSError):
            cfg.home.chmod(0o700)
    await asyncio.to_thread(reap_orphans, cfg.run_dir)      # what a crashed core left running (D-47)

    server = IpcServer(
        factory,
        socket_path=_ipc_socket(cfg, args.socket),
        idle_exit_s=idle,
        confirm_timeout_s=float(cfg.data.get("safety", {}).get("confirm_timeout_sec", 20)),
        takeover_timeout_s=float((cfg.data.get("browser") or {}).get("takeover_timeout_s", 600)),
        status_extra=lambda: {"router": {"enabled": bool((cfg.data.get("router") or {}).get("enabled", False))},
                              "dry_run": args.dry_run},
        speaker_factory=None if getattr(args, "no_speech", False) else _speaker_factory(cfg),
        remembered=_remembered(cfg),
        approver=_approver(args),
    )
    clear = (lambda: _clear_shots(cfg)) if not args.socket else (lambda: 0)
    clear()                 # left by a core that crashed
    try:
        reason = await server.run()
    except IpcError as e:
        print(f"timmy-core serve: {e.message}", file=sys.stderr)
        return 2
    clear()
    print(f"[timmy] core exited ({reason})", file=sys.stderr)
    return 0


def _clear_shots(cfg) -> int:
    """Screenshots last for the current session only, unless you asked to keep them."""
    from types import SimpleNamespace

    from .tools.perception import _debug
    from .tools.shots import clear_shots
    return 0 if _debug(SimpleNamespace(cfg=cfg)) else clear_shots(cfg.run_dir / "shots")


def _approver(args):
    """The app's own core lets only Timmy.app approve Tier 3. Other sockets are test cores."""
    from .ipc.approver import Approver
    a = Approver() if not args.socket else None
    if a is not None and not a.usable:
        print("[timmy] no signed Timmy.app is installed, so any program of yours can approve Tier 3", file=sys.stderr)
    return a if a is not None and a.usable else None


def cmd_allowed(cfg, args) -> int:
    r = _remembered(cfg)
    if args.action == "forget-all":
        print(f"forgot {r.forget()} rule(s); Timmy asks again for all of them")
        return 0
    if args.action == "forget":
        if not args.rule:
            print("usage: timmy-core allowed forget <rule>", file=sys.stderr)
            return 2
        n = r.forget(args.rule)
        print(f"forgot {args.rule}" if n else f"{args.rule} wasn't remembered")
        return 0 if n else 1
    rules = r.rules()
    if not rules:
        print("No 'always allow' answers. Timmy asks as usual.")
    for rule, info in sorted(rules.items()):
        print(f"{rule:32s} since {info.get('since', '?')}   e.g. {info.get('example', '')[:70]}")
    return 0


def cmd_quick_answers(cfg, args) -> int:
    from .habits import Habits
    h = Habits(cfg.state_dir / "quick-answers.json")
    if args.action == "forget-all":
        print(f"forgot {h.forget()} quick answer(s), and which questions you asked")
        return 0
    if args.action == "forget":
        n = h.forget(args.id) if args.id else 0
        print(f"forgot {args.id}" if n else "usage: timmy-core quick-answers forget <id> (the first column of the list)")
        return 0 if n else 1
    made = h.all()
    if not made:
        print("No quick answers yet. Timmy makes one when you keep asking the same thing.")
    for k, m in made.items():
        print(f"{k}  used {m.get('used', 0)}x since {m.get('since', '?')}   {m['example'][:60]}   ->  {m['tool']} {json.dumps(m['args'], ensure_ascii=False)[:60]}")
    return 0


def _remembered(cfg):
    from .safety.remembered import Remembered
    home = Path(str((cfg.data.get("paths") or {}).get("home", "~/.timmy"))).expanduser()
    return Remembered(home / "state" / "always-allow.json")


def _speaker_factory(cfg):
    """One voice engine per core process (loaded on the first spoken reply), a fresh Speaker per utterance."""
    box: dict = {}

    def make():
        from .voice.tts import DeviceSink, Speaker, make_engine
        if "engine" not in box:
            eng = make_engine(cfg)
            eng.warm()
            box["engine"] = eng
        return Speaker(box["engine"], DeviceSink())
    return make


async def cmd_client(cfg, args) -> int:
    from .ipc.client import CoreClient, IpcError, run_client, tty_confirm
    sock = _ipc_socket(cfg, args.socket)
    if args.method:
        try:
            async with CoreClient(sock) as c:
                result = await c.call(args.method, timeout=10.0)
        except IpcError as e:
            print(json.dumps({"ok": False, "error": {"code": e.code, "message": e.message}}) if args.json
                  else f"timmy-core client: {e.code}: {e.message}", file=sys.stdout if args.json else sys.stderr)
            return 2
        print(json.dumps(result, indent=None if args.json else 2, ensure_ascii=False))
        return 0
    if not args.text:
        print("timmy-core client: give a request text, or --status/--stop/--ping/--shutdown", file=sys.stderr)
        return 2
    return await run_client(args.text, socket_path=sock, modality="voice" if args.voice else "text",
                            image=str(Path(args.image).expanduser().resolve()) if args.image else None,
                            json_mode=args.json, confirm_fn=tty_confirm(yes_tier2=args.yes))


def cmd_phone(cfg, args) -> int:
    from .phone import tailnet
    from .phone.devices import Devices
    mine = cfg.data.get("phone") or {}
    port = args.port or int(mine.get("port", 8788))
    home = Path(os.path.expandvars(str((cfg.data.get("paths") or {}).get("home", "~/.timmy")))).expanduser()
    devices = Devices(home / "state" / "phone")
    if args.action == "serve":
        import logging

        from .config import REPO_ROOT
        from .ipc.server import DEFAULT_SOCKET
        from .phone.link import Link, core_starter
        from .phone.server import Door, serve
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        sock = (cfg.data.get("ipc") or {}).get("socket") or DEFAULT_SOCKET
        door = Door(devices, Link(sock, core_starter(REPO_ROOT / "core")), tailnet.Hosts(mine.get("hosts") or ()), mine.get("buttons") or ())
        asyncio.run(serve(door, port, until_stdin_closes=args.with_app))
        return 0
    if args.action == "remove":
        gone = bool(args.id) and devices.remove(args.id)
        print("Removed." if gone else "There's no phone with that id. See `timmy-core phone list`.")
        return 0 if gone else 1
    net = tailnet.status(port) if args.action in ("pair", "address") else {}
    address = f"https://{net['name']}" if net.get("shared") else f"http://127.0.0.1:{port}"
    if args.action == "pair":
        out = {"code": devices.new_code(), "address": address, **net}
        text = f"Code: {out['code']}  (works once, for five minutes)\nOpen {address} on your phone."
    elif args.action == "list":
        out = {"devices": devices.all()}
        text = "\n".join(f"{d['id']}  {d['name']}  since {time.strftime('%Y-%m-%d', time.localtime(d['since']))}" for d in out["devices"]) or "No phones are paired."
    else:
        out, text = {"address": address, **net}, address
    if not net.get("shared") and args.action != "list":
        text += f"\nOnly this Mac can open that. To reach it from your phone, see docs/phone.md (tailscale serve --bg {port})."
    if net.get("public"):
        text += "\nCareful: Tailscale Funnel is on for it, so the whole internet can open the page. Turn it off: tailscale funnel reset"
    print(json.dumps(out) if args.json else text)
    return 0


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
    from .voice.cli import add_parser as _voice_parser
    _voice_parser(sub)
    ap_ = sub.add_parser("apps", help="app drawers: `apps refresh` regenerates one skill per installed app")
    ap_.add_argument("action", choices=["refresh", "list"])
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
    ph = sub.add_parser("phone", help="Timmy on your phone: serve the page, pair a phone, list or remove phones (docs/phone.md)")
    ph.add_argument("action", choices=["serve", "pair", "list", "remove", "address"])
    ph.add_argument("id", nargs="?", help="the phone to remove (see `list`)")
    ph.add_argument("--port", type=int, help="default: phone.port or 8788")
    ph.add_argument("--json", action="store_true", help="for the app")
    ph.add_argument("--with-app", action="store_true", help="stop when standard input closes, so it can't outlive the app")
    al = sub.add_parser("allowed", help="list or forget your 'always allow' answers")
    al.add_argument("action", nargs="?", choices=["list", "forget", "forget-all"], default="list")
    al.add_argument("rule", nargs="?")
    qa = sub.add_parser("quick-answers", help="list or forget the quick answers Timmy made for questions you repeat")
    qa.add_argument("action", nargs="?", choices=["list", "forget", "forget-all"], default="list")
    qa.add_argument("id", nargs="?")
    sv = sub.add_parser("serve", help="serve the IPC socket for the menu-bar app (docs/ipc.md)")
    sv.add_argument("--socket", help="socket path (default: ipc.socket or ~/.timmy/run/core.sock)")
    sv.add_argument("--idle-exit", type=float, help="exit after this many seconds with no client and nothing "
                                                    "running (default: ipc.idle_exit_s or 600; 0 = never)")
    sv.add_argument("--dry-run", action="store_true", help="tools describe what they would do and do nothing")
    sv.add_argument("--workspace", help="the agent's own folder (default: paths.workspace)")
    sv.add_argument("--no-speech", action="store_true", help="never speak voice replies (they are still shown)")
    sv.add_argument("--config", help="use this config file instead of ~/.timmy/config.yaml (demos, evals)")
    cl = sub.add_parser("client", help="send one request to a running `serve` and print its events")
    cl.add_argument("text", nargs="?")
    cl.add_argument("--socket", help="socket path (default: ipc.socket or ~/.timmy/run/core.sock)")
    cl.add_argument("--json", action="store_true", help="one JSON object per line on stdout, for scripts")
    cl.add_argument("--voice", action="store_true", help="send modality=voice (the reply is meant to be spoken)")
    cl.add_argument("--image", help="attach an image file")
    cl.add_argument("--yes", action="store_true", help="auto-allow plain Tier 2 confirmations "
                                                       "(never Tier 3, never always-ask ones)")
    g = cl.add_mutually_exclusive_group()
    for meth in ("status", "stop", "ping", "shutdown"):
        g.add_argument(f"--{meth}", dest="method", action="store_const", const=meth, help=f"send `{meth}` and print the result")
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
    elif args.cmd == "serve" and getattr(args, "config", None):
        cfg = load_config(user_path=args.config)
    else:
        cfg = load_config()
    if args.cmd == "voice":
        from .voice.cli import run as voice_run
        sys.exit(asyncio.run(voice_run(cfg, args)))
    if args.cmd == "apps":
        from .skills.appdrawers import generate
        home = (cfg.data.get("paths") or {}).get("home", "~/.timmy")
        out = Path(os.path.expandvars(str(home))).expanduser() / "app-drawers"
        if args.action == "refresh":
            print(generate(out))
        else:
            for d in sorted(out.glob("app-*/SKILL.md")):
                print(d.parent.name)
        return
    if args.cmd == "models":
        asyncio.run(cmd_list(cfg) if args.action == "list" else cmd_demo(cfg))
    elif args.cmd == "run":
        sys.exit(asyncio.run(cmd_run(cfg, args)))
    elif args.cmd == "allowed":
        sys.exit(cmd_allowed(cfg, args))
    elif args.cmd == "quick-answers":
        sys.exit(cmd_quick_answers(cfg, args))
    elif args.cmd == "phone":
        sys.exit(cmd_phone(cfg, args))
    elif args.cmd == "serve":
        sys.exit(asyncio.run(cmd_serve(cfg, args)))
    elif args.cmd == "client":
        sys.exit(asyncio.run(cmd_client(cfg, args)))
    elif args.cmd == "ask-timmy":
        sys.exit(asyncio.run(cmd_ask_timmy(cfg, args)))
    else:
        asyncio.run(cmd_ask(cfg, args.role, args.text, args.think))


if __name__ == "__main__":
    main()
