"""Does the real model use an app's bridge when you ask in everyday words? Nothing real happens: the bridges give made-up
answers (pretend_server.py) and everything that would change something is a dry run.

From timmy/core:  .venv/bin/python ../eval/bridges/run_bridge_eval.py [--only music,utm] [--repeats 2]"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "core" / "src"))


async def main(a: argparse.Namespace) -> None:
    from timmy_core import bridges
    from timmy_core.safety.confirm import ScriptedBroker
    from timmy_core.agent.loop import Agent
    from timmy_core.config import load_config
    from timmy_core.models.llamacpp import LlamaRouterBackend
    from timmy_core.models.manager import ModelManager
    from timmy_core.safety.audit import AuditLog
    from timmy_core.safety.policy import Policy
    from timmy_core.skills.activate import SkillManager
    from timmy_core.skills.appdrawers import generate
    from timmy_core.skills.catalog import discover, skill_dirs

    run = Path.home() / "timmy-sandbox" / "eval" / ("bridges-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    (run / "app-drawers").mkdir(parents=True)
    generate(run / "app-drawers")
    cfg = load_config()
    cat = discover([*(d for d in skill_dirs(cfg) if Path(d[0]).name != "app-drawers"), (run / "app-drawers", True)])
    by_drawer = bridges.by_drawer()
    for n in cat.names():
        s = cat.get(n)
        if n in by_drawer and s.mcp:
            s.mcp = dataclasses.replace(s.mcp, args=[str(HERE / "pretend_server.py"), by_drawer[n]])
    backend = LlamaRouterBackend(cfg)
    manager = ModelManager(cfg, backend)
    tasks = [t for t in yaml.safe_load((HERE / "tasks.yaml").read_text())
             if not a.only or t["want"][0].split("/")[0] in a.only.split(",")]
    good, rows = 0, []
    try:
        for rep in range(a.repeats):
            for i, t in enumerate(tasks):
                ws = run / f"{rep}-{i}"
                ws.mkdir()
                for f in re.findall(r"[\w-]+\.(?:docx|blend|scad|nef|stl)\b", t["ask"]):       # Timmy may look whether it's there
                    (ws / f).write_bytes(b"x")
                log = run / "audit" / f"{rep}-{i}.jsonl"
                log.parent.mkdir(exist_ok=True)
                skills = SkillManager(cat, cfg=cfg, log_dir=run / "logs")
                agent = Agent(cfg, backend, manager, policy=Policy(cfg, trust_mode=True, workspace=ws), audit=AuditLog(log),
                              broker=ScriptedBroker(default=False), workspace=ws, dry_run=True, skills=skills, step_budget=8, time_budget_s=90)
                t0, err = time.monotonic(), ""
                try:
                    await asyncio.wait_for(agent.run(t["ask"]), 120)
                except Exception as e:  # noqa: BLE001
                    err = repr(e)[:120]
                await skills.close()
                calls = [(c["function"]["name"], c["function"]["arguments"]) for m in agent.messages for c in m.get("tool_calls") or []]
                want = [f"mcp__{bridges.drawer_of(w.split('/')[0])}__{w.split('/')[1]}" for w in t["want"]]
                ok = any(n in want and str(t.get("has", "")).casefold() in json.dumps(x, ensure_ascii=False).casefold() for n, x in calls)
                good += ok
                rows.append((ok, t["ask"], time.monotonic() - t0))
                print(f"{'ok ' if ok else 'NO '} {time.monotonic() - t0:5.1f}s  {t['ask']}" +
                      ("" if ok else f"   {err} " + "; ".join(f"{n}({str(x)[:70]})" for n, x in calls)), flush=True)
    finally:
        await manager.shutdown()
    print(f"{good}/{len(rows)} used the right bridge tool")


p = argparse.ArgumentParser()
p.add_argument("--only", default="")
p.add_argument("--repeats", type=int, default=1)
asyncio.run(main(p.parse_args()))
