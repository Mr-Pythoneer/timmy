"""`timmy-core` command line (Phase 1: model layer only).

    uv run timmy-core models list
    uv run timmy-core models demo            # lazy load -> answer -> RAM -> unload -> router stops
    uv run timmy-core ask chat "hi timmy"     # one question to a role's model
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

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


def main() -> None:
    ap = argparse.ArgumentParser(prog="timmy-core")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("models")
    m.add_argument("action", choices=["list", "demo"])
    a = sub.add_parser("ask")
    a.add_argument("role")
    a.add_argument("text")
    a.add_argument("--think", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    if args.cmd == "models":
        asyncio.run(cmd_list(cfg) if args.action == "list" else cmd_demo(cfg))
    else:
        asyncio.run(cmd_ask(cfg, args.role, args.text, args.think))


if __name__ == "__main__":
    main()
