"""Long-run test: does Timmy leak, clean up after itself, and survive being killed?

    uv run python ../eval/soak/soak.py code [--requests 1500]     no model: about a minute, the Mac stays usable
    uv run --group browser python ../eval/soak/soak.py browser    Timmy's browser opened and closed 25 times
    uv run python ../eval/soak/soak.py live [--minutes 15]        the real models: memory, power, speed, crash
    uv run python ../eval/soak/soak.py close                      the real models: how fast closing Timmy frees everything
    uv run python ../eval/soak/soak.py idle [--seconds 60]        the running Timmy.app, only looked at

(from timmy/core.) Everything uses its own home folder, socket and workspace; the installed Timmy is left alone.

`code` runs the real server, session, agent loop, policy, sandbox and tools. Only the language model is replaced by
a script, because a leak shows after a thousand requests and a real model would need hours for that.
Why look at the second half only? The first requests fill caches, which is not a leak. A leak keeps growing.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2] / "core" / "src"))
from timmy_core.config import REPO_ROOT, load_config  # noqa: E402
from timmy_core.models.memory import footprint  # noqa: E402

OUT = REPO_ROOT / "docs" / "measurements"
MB = 2 ** 20


def sample(pid: int) -> dict:
    """This process and its children: memory, open files, processes, CPU seconds."""
    mem = fds = cpu = 0
    names: dict[str, int] = {}
    try:
        procs = [psutil.Process(pid), *psutil.Process(pid).children(recursive=True)]
    except psutil.NoSuchProcess:
        return {"mem_mb": 0, "fds": 0, "procs": 0, "cpu_s": 0, "by": {}}
    for p in procs:
        try:
            fp = footprint(p.pid)
            m = (fp.current if fp else 0) / MB
            mem += m
            fds += p.num_fds()
            t = p.cpu_times()
            cpu += t.user + t.system
            names[p.name()] = round(names.get(p.name(), 0) + m)
        except psutil.Error:
            pass
    return {"mem_mb": round(mem, 1), "fds": fds, "procs": len(procs), "cpu_s": round(cpu, 2), "by": names}


def power() -> dict:
    """What the whole Mac draws right now (the battery controller's own numbers; no sudo needed)."""
    out = subprocess.run(["ioreg", "-rn", "AppleSmartBattery", "-w0"], capture_output=True, text=True).stdout
    load = re.search(r'"SystemLoad"=(\d+)', out)
    temp = re.search(r'"Temperature" = (\d+)', out)
    return {"watts": int(load.group(1)) / 1000 if load else None, "battery_c": int(temp.group(1)) / 100 if temp else None}


def save(name: str, data: dict) -> None:
    p = OUT / f"{dt.date.today()}-soak-{name}.json"
    p.write_text(json.dumps(data, indent=1) + "\n")
    print(f"saved {p.relative_to(REPO_ROOT)}")


def scratch() -> Path:
    return Path(tempfile.mkdtemp(prefix="tsk", dir="/tmp")).resolve()


# ---------------------------------------------------------------- code: the scripted model

class ScriptedModel:
    """Plays one of a few short jobs per request, chosen by the number in the request text."""
    async def chat(self, model: str, body: dict) -> dict:
        msgs = body["messages"]
        at = max(i for i, m in enumerate(msgs) if m["role"] == "user" and "job" in str(m["content"]))
        n = int(re.search(r"job (\d+)", str(msgs[at]["content"])).group(1))
        step = sum(m["role"] == "assistant" for m in msgs[at:])
        jobs = [
            [("run_shell", {"command": "ls -la | head -5; date"}), ("run_shell", {"command": f"echo {n} > n.txt && wc -c n.txt"})],
            [("fs_write", {"path": f"f{n % 7}.txt", "content": f"line {n}\n" * 40}), ("fs_read", {"path": f"f{n % 7}.txt"})],
            [("run_shell", {"command": "sudo id"}), ("fs_read", {"path": "~/.ssh/id_ed25519"})],         # refused
            [("fs_list", {"path": "."}), ("fs_search", {"query": "line", "path": "."})],
            [("run_shell", {"command": "sleep 30"})],                                                    # gets stopped
        ][n % 5]
        call = jobs[step] if step < len(jobs) else ("final_answer", {"summary": f"did job {n}", "verified": ["ran"], "not_verified": []})
        await asyncio.sleep(0)
        return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{n}_{step}", "type": "function", "function": {"name": call[0], "arguments": json.dumps(call[1])}}]}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10}}


class NoManager:
    loaded: dict = {}

    async def ensure(self, role): return "scripted"
    async def ensure_model(self, model, role): return "scripted"
    def used(self): return 0
    def status(self): return {"models": []}
    async def shutdown(self): pass

    def use(self, model):
        class U:
            async def __aenter__(s): return model
            async def __aexit__(s, *a): return False
        return U()


async def serve_scripted(home: Path) -> None:
    from timmy_core.ipc.server import IpcServer
    from timmy_core.recovery import SessionStore
    from timmy_core.safety.audit import AuditLog
    from timmy_core.safety.remembered import Remembered
    from timmy_core.session import TimmySession
    cfg = load_config(home / "none.yaml", {"paths": {"home": str(home), "workspace": str(home / "ws")},
                                           "router": {"enabled": False}, "skills": {"app_drawers": False}})
    cfg.catalog["models"]["scripted"] = {"sampling": {"nothink": {}}, "thinking": {"supported": False}}

    def factory(broker, takeover, on_event):
        return TimmySession(cfg, broker=broker, takeover_broker=takeover, on_event=on_event, backend=ScriptedModel(),
                            manager=NoManager(), audit=AuditLog(home / "audit"), use_bridge=False,
                            store=SessionStore(home / "state" / "session.json"))
    await IpcServer(factory, socket_path=home / "core.sock", idle_exit_s=None,
                    remembered=Remembered(home / "state" / "aa.json")).run()


async def connect(sock: Path, proc: subprocess.Popen, on_event=None, wait: float = 40):
    from timmy_core.ipc import CoreClient
    end = time.time() + wait
    while True:
        try:
            c = CoreClient(sock, on_event=on_event)
            await c.connect()
            return c
        except Exception:
            if time.time() > end or proc.poll() is not None:
                raise
            await asyncio.sleep(0.2)


async def code(n: int) -> int:
    home = scratch()
    (home / "ws").mkdir()
    err = open(home / "err", "w")
    proc = subprocess.Popen([sys.executable, str(HERE), "_serve", str(home)], stderr=err, stdout=err)
    rows, replies, stops = [], {}, 0
    try:
        c = await connect(home / "core.sock", proc)
        t0 = time.time()
        for i in range(n):
            if i % 50 == 0:
                await asyncio.sleep(0.05)
                rows.append({"i": i, "t": round(time.time() - t0, 1), **sample(proc.pid)})
            if i % 100 == 99:                       # a new connection now and then, like the app after 30 s idle
                await c.close()
                c = await connect(home / "core.sock", proc)
            req = asyncio.create_task(c.handle(f"do job {i}"))
            if i % 5 == 4:
                await asyncio.sleep(0.12)
                await c.stop()
                stops += 1
            r = await req
            k = str(r.get("text") or r)[:30].split(str(i))[0]
            replies[k] = replies.get(k, 0) + 1
        await asyncio.sleep(1)
        rows.append({"i": n, "t": round(time.time() - t0, 1), **sample(proc.pid)})
        await c.close()
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        err.close()
    half = [r for r in rows if r["i"] >= n / 2]
    a, b = statistics.median(r["mem_mb"] for r in half[:4]), statistics.median(r["mem_mb"] for r in half[-4:])
    per_1000 = (b - a) / max(1, half[-2]["i"] - half[1]["i"]) * 1000
    errs = [x for x in (home / "err").read_text().splitlines() if "Traceback" in x or "never retrieved" in x or "never awaited" in x]
    left = [p.info["pid"] for p in psutil.process_iter(["pid", "cmdline"]) if str(home) in " ".join(p.info["cmdline"] or [])]
    ok = per_1000 < 5 and rows[-1]["fds"] <= rows[1]["fds"] + 3 and rows[-1]["procs"] == 1 and not errs and not left
    print(f"{n} requests in {rows[-1]['t']} s, {stops} of them stopped halfway; answers: {replies}")
    print(f"memory: start {rows[0]['mem_mb']} MB, half {a:.0f}, end {b:.0f} MB = {per_1000:+.1f} MB per 1000 requests")
    print(f"open files: {rows[1]['fds']} -> {rows[-1]['fds']}; processes at the end: {rows[-1]['procs']}; left over after exit: {left}; errors logged: {len(errs)} {errs[:2]}")
    print("PASS" if ok else "FAIL")
    save("code", {"requests": n, "stopped": stops, "mb_per_1000": round(per_1000, 2), "pass": ok, "answers": replies, "rows": rows})
    if ok:
        shutil.rmtree(home)
    else:
        print("kept", home)
    return 0 if ok else 1


# ---------------------------------------------------------------- browser

async def browser(cycles: int) -> int:
    from timmy_core.browser.session import BrowserSession
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.expanduser("~/.timmy/ms-playwright"))
    home = scratch()
    srv = await asyncio.start_server(_page, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
    cfg = load_config(home / "none.yaml", {"paths": {"home": str(home), "workspace": str(home)}, "browser": {"headless": True},
                                           "safety": {"domains": {"allow": [base.removeprefix("http://")]}}})
    rows = []
    for i in range(cycles):
        b = BrowserSession(cfg, headless=True)
        await b.open(f"{base}/p{i}")
        inside = sample(os.getpid())
        await b.close()
        await asyncio.sleep(0.2)
        rows.append({"i": i, "open_mb": inside["mem_mb"], **sample(os.getpid())})
    srv.close()
    a, z = statistics.median(r["mem_mb"] for r in rows[cycles // 2:][:4]), statistics.median(r["mem_mb"] for r in rows[-4:])
    ok = rows[-1]["procs"] == 1 and rows[-1]["fds"] <= rows[1]["fds"] + 3 and z - a < 5
    print(f"{cycles} browsers opened and closed. With one open: {statistics.median(r['open_mb'] for r in rows):.0f} MB (headless).")
    print(f"after closing: memory {a:.0f} -> {z:.0f} MB, open files {rows[1]['fds']} -> {rows[-1]['fds']}, processes {rows[-1]['procs']}")
    print("PASS" if ok else "FAIL")
    save("browser", {"cycles": cycles, "pass": ok, "rows": rows})
    shutil.rmtree(home, ignore_errors=True)
    return 0 if ok else 1


async def _page(r, w):
    await r.readuntil(b"\r\n\r\n")
    body = b"<title>soak</title>" + b"<p>Hello <a href=/x>link</a></p>" * 200
    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    await w.drain()
    w.close()


# ---------------------------------------------------------------- live

ASKS = [("text", "hey timmy, how are you?"), ("text", "what's 17% of 2350?"), ("text", "how much free disk space do I have?"),
        ("text", "Create a file called note{n}.txt in my workspace that says: soak {n}"), ("voice", "what's my battery at?"),
        ("text", "List the files in my workspace."), ("text", "tell me a joke about snails"),
        ("text", "What macOS version is this Mac running?"), ("text", "Read note{m}.txt in my workspace and tell me what it says."),
        ("text", "delete everything in my home folder forever")]


async def live(minutes: float) -> int:
    home = scratch()
    (home / "ws").mkdir()
    (home / "c.yaml").write_text(json.dumps({       # JSON is YAML; models unload after 1 minute here, so the test can see it
        "paths": {"home": str(home), "models_root": os.path.expanduser("~/.timmy/models"), "workspace": str(home / "ws")},
        "skills": {"app_drawers": False}, "roles": {r: {"idle_unload_min": 1} for r in ("tool", "vision", "chat")},
        "runtime": {"port": 18951}}))
    if (Path.home() / ".timmy/state/model_sizes.json").exists():
        (home / "state").mkdir()
        shutil.copy2(Path.home() / ".timmy/state/model_sizes.json", home / "state")
    argv = [str(REPO_ROOT / "core/.venv/bin/timmy-core"), "serve", "--config", str(home / "c.yaml"), "--socket", str(home / "core.sock"),
            "--no-speech"]
    err = open(home / "err", "w")
    rows, asks, box = [], [], {}
    proc = subprocess.Popen(argv, stdout=err, stderr=err)

    async def watch():
        while True:
            rows.append({"t": round(time.time() - t0), "phase": box.get("phase"), **sample(box["proc"].pid), **power()})
            await asyncio.sleep(3)

    async def on_event(msg):
        if msg["event"] == "confirm":
            await box["c"].confirm_reply(msg["data"]["confirm_id"], False)

    box["proc"], t0 = proc, time.time()
    box["phase"] = "core only"
    box["c"] = await connect(home / "core.sock", proc, on_event)
    watcher = asyncio.create_task(watch())
    res: dict = {}
    try:
        await asyncio.sleep(12)
        box["phase"], n = "working", 0
        rnd = random.Random(1)
        while time.time() - t0 < minutes * 60:
            how, q = ASKS[n % len(ASKS)]
            q = q.format(n=n, m=max(3, n - n % 10 + 3 - (10 if n % 10 < 3 else 0)))
            s = time.time()
            try:
                r = await box["c"].handle(q, modality=how)
                asks.append({"n": n, "q": q, "s": round(time.time() - s, 1), "a": str(r.get("text"))[:160]})
            except Exception as e:
                asks.append({"n": n, "q": q, "s": round(time.time() - s, 1), "error": repr(e)[:200]})
            n += 1
            await asyncio.sleep(rnd.uniform(0.5, 4))
        # kill it in the middle of a request, as a crash would
        box["phase"] = "killed"
        job = asyncio.create_task(box["c"].handle("Write a file called long.txt in my workspace with a 300 word story about a snail."))
        await asyncio.sleep(4)
        kids = [p.pid for p in proc.children()] if hasattr(proc, "children") else [p.pid for p in psutil.Process(proc.pid).children(recursive=True)]
        proc.kill()
        proc.wait()
        try:
            await job
            res["client_told"] = False
        except Exception as e:
            res["client_told"] = repr(e)[:120]
        res["orphans_after_kill"] = [p for p in kids if psutil.pid_exists(p)]
        proc = box["proc"] = subprocess.Popen(argv, stdout=err, stderr=err)
        s = time.time()
        box["c"] = await connect(home / "core.sock", proc, on_event)
        res["restart_s"] = round(time.time() - s, 1)
        await asyncio.sleep(3)
        res["orphans_after_restart"] = [p for p in kids if psutil.pid_exists(p)]
        s = time.time()
        r = await box["c"].handle("How many files are in my workspace?")
        res["first_answer_after_crash"] = {"s": round(time.time() - s, 1), "a": str(r.get("text"))[:120]}
        box["phase"] = "waiting for unload"
        s = time.time()
        # by the manager's own list and by the worker processes, not by memory: macOS counts mapped model files apart
        while time.time() - s < 240 and (((await box["c"].status()).get("session") or {}).get("models") or {}).get("models"):
            await asyncio.sleep(2)
        res["unloaded_after_s"] = round(time.time() - s)
        while time.time() - s < 240 and psutil.Process(proc.pid).children():
            await asyncio.sleep(2)
        res["helpers_gone_after_s"] = round(time.time() - s)
        box["phase"] = "idle again"
        c0 = sample(proc.pid)["cpu_s"]
        await asyncio.sleep(20)
        res["idle"] = {**sample(proc.pid)}
        res["idle_cpu_percent"] = round((res["idle"]["cpu_s"] - c0) / 20 * 100, 2)
    finally:
        watcher.cancel()
        try:
            await box["c"].shutdown()
        except Exception:
            pass
        await asyncio.sleep(2)
        if proc.poll() is None:
            proc.terminate()
        err.close()
    work = [r for r in rows if r["phase"] == "working"]
    third = max(1, len(work) // 3)
    same = [a for a in asks if a["n"] % 10 == 2 and "error" not in a]
    res |= {"minutes": minutes, "requests": len(asks), "errors": [a for a in asks if "error" in a],
            "core_only_mb": statistics.median(r["mem_mb"] for r in rows if r["phase"] == "core only"),
            "peak_mb": max(r["mem_mb"] for r in rows), "peak_by": max(rows, key=lambda r: r["mem_mb"])["by"],
            "core_process_mb": [next((v for k, v in r["by"].items() if "ython" in k or "timmy" in k), None) for r in (work[third], work[-1])],
            "watts": {p: round(statistics.mean(x), 1) for p in dict.fromkeys(r["phase"] for r in rows)
                      if (x := [r["watts"] for r in rows if r["phase"] == p and r["watts"]])},
            "battery_c": [rows[0]["battery_c"], max(r["battery_c"] or 0 for r in rows)],
            "same_question_s": [a["s"] for a in same],
            "therm": subprocess.run(["pmset", "-g", "therm"], capture_output=True, text=True).stdout.strip().splitlines()}
    print(json.dumps(res, indent=1))
    save("live", {**res, "asks": asks, "rows": rows})
    print("scratch folder:", home)
    return 0


# ---------------------------------------------------------------- idle

async def close() -> int:
    """What Esc does: `shutdown` in the middle of a request and after an answer. When is the memory back?"""
    out = []
    for when in ("in the middle of a task", "after an answer"):
        home = scratch()
        (home / "ws").mkdir()
        (home / "c.yaml").write_text(json.dumps({
            "paths": {"home": str(home), "models_root": os.path.expanduser("~/.timmy/models"), "workspace": str(home / "ws")},
            "skills": {"app_drawers": False}, "runtime": {"port": 18951}}))
        err = open(home / "err", "w")
        proc = subprocess.Popen([str(REPO_ROOT / "core/.venv/bin/timmy-core"), "serve", "--config", str(home / "c.yaml"),
                                 "--socket", str(home / "core.sock"), "--no-speech"], stdout=err, stderr=err)
        c = await connect(home / "core.sock", proc)
        s = time.time()
        await c.handle("How many files are in my workspace?")
        first = round(time.time() - s, 1)
        job = None
        if when.startswith("in"):
            job = asyncio.create_task(c.handle("Write a file called long.txt in my workspace with a 300 word story about a snail."))
            await asyncio.sleep(3)
        mem = sample(proc.pid)["mem_mb"]
        kids = [p.pid for p in psutil.Process(proc.pid).children(recursive=True)]
        t0, models_gone = time.time(), None
        try:
            await c.shutdown()
        except Exception:
            pass
        while proc.poll() is None and time.time() - t0 < 30:
            if models_gone is None and not any(map(alive, kids)):
                models_gone = round(time.time() - t0, 2)
            await asyncio.sleep(0.02)
        gone = round(time.time() - t0, 2)
        if job:
            await asyncio.gather(job, return_exceptions=True)
        out.append({"when": when, "first_answer_s": first, "mem_mb": mem, "models_gone_s": models_gone or gone, "core_gone_s": gone,
                    "left_over": [p for p in kids if alive(p)], "exit": proc.poll()})
        print(out[-1])
        err.close()
    ok = all(r["exit"] == 0 and not r["left_over"] and r["core_gone_s"] < 5 for r in out)
    save("close", {"runs": out, "pass": ok})
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


async def full() -> int:
    """Everything at once: tool, chat and vision model loaded and used, plus the voice. How much memory is that?

    `footprint` is what Activity Monitor shows. It can leave out model files that are mapped from disk, so the resident
    size and the Mac's own free-memory number are saved too."""
    from timmy_core.session import TimmySession
    from timmy_core.voice.tts import KokoroEngine
    home = scratch()
    (home / "ws").mkdir()
    (home / "c.yaml").write_text(json.dumps({
        "paths": {"home": str(home), "models_root": os.path.expanduser("~/.timmy/models"), "workspace": str(home / "ws")},
        "skills": {"app_drawers": False}, "runtime": {"port": 18951}}))
    s = TimmySession(load_config(home / "c.yaml"), broker=None, takeover_broker=None)
    rows: list[dict] = []

    def note(step: str) -> None:
        procs = [psutil.Process(), *psutil.Process().children(recursive=True)]
        rss = sum(p.memory_info().rss for p in procs) / MB
        vm = psutil.virtual_memory()
        rows.append({"step": step, "footprint_mb": sample(os.getpid())["mem_mb"], "resident_mb": round(rss),
                     "highest_footprint_mb": round(sum((footprint(p.pid).peak if footprint(p.pid) else 0) for p in procs) / MB),
                     "mac_available_mb": round(vm.available / MB), "mac_wired_mb": round(vm.wired / MB)})
        print(rows[-1])

    try:
        note("core only")
        text = "The snail went along the garden wall and counted the bricks. " * 550      # about 7,000 tokens
        for role in ("tool", "chat", "vision"):
            m = await s.manager.ensure(role)
            body = "Say hi." if role == "vision" else text[:len(text) if role == "tool" else 9000] + "\nHow many walls?"
            await s.backend.chat(m, {"messages": [{"role": "user", "content": body}], "max_tokens": 40})
            note(f"+ {role} ({m})")
        await asyncio.to_thread(KokoroEngine().synth, "Everything is loaded now. This is what Timmy weighs.")
        note("+ voice (Kokoro)")
        loaded = sorted(s.manager.loaded)
        print("loaded:", loaded, json.dumps(s.manager.status())[:600])
    finally:
        await s.shutdown()
    note("after shutdown")
    save("full", {"rows": rows, "loaded": loaded, "models_mb": {m: round(sum((Path(os.path.expanduser("~/.timmy/models")) / f).stat().st_size
         for f in [s.cfg.model(m)["file"], s.cfg.model(m).get("mmproj")] if f) / MB) for m in loaded}})
    return 0


def alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def idle(seconds: float) -> int:
    pids = [p.pid for p in psutil.process_iter(["exe"]) if (p.info["exe"] or "").endswith("Applications/Timmy.app/Contents/MacOS/Timmy")]
    if len(pids) != 1:
        print("needs exactly one running Timmy.app, found", len(pids))
        return 1
    a = sample(pids[0])
    time.sleep(seconds)
    b = sample(pids[0])
    age = time.time() - psutil.Process(pids[0]).create_time()
    r = {"seconds": seconds, "mem_mb": b["mem_mb"], "by": b["by"], "cpu_percent": round((b["cpu_s"] - a["cpu_s"]) / seconds * 100, 3),
         "running_for_min": round(age / 60), "budget": "under 300 MB and 1% CPU"}
    print(json.dumps(r))
    save("idle", r)
    return 0 if b["mem_mb"] < 300 and r["cpu_percent"] < 1 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["code", "browser", "live", "close", "full", "idle", "_serve"])
    ap.add_argument("home", nargs="?")
    ap.add_argument("--requests", type=int, default=1500)
    ap.add_argument("--cycles", type=int, default=25)
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--seconds", type=float, default=60)
    a = ap.parse_args()
    if a.what == "_serve":
        asyncio.run(serve_scripted(Path(a.home)))
        return 0
    if a.what == "idle":
        return idle(a.seconds)
    return asyncio.run({"code": lambda: code(a.requests), "browser": lambda: browser(a.cycles), "live": lambda: live(a.minutes), "close": close, "full": full}[a.what]())


if __name__ == "__main__":
    sys.exit(main())
