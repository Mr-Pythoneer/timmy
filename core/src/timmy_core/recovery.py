"""Crash recovery: what a new core needs after the last one died without cleaning up.

Two small things live here (DECISIONS D-47):

1. SessionStore: the last few turns and the request that was running, in ~/.timmy/state/session.json (0600).
   A new core picks the conversation up again if it is fresh. It never repeats the interrupted request, because
   some of its steps may already have happened: it only tells the model what was going on.
2. Children: which helper processes (llama-server, whisper-server) a core started. If that core is dead, the next
   one stops them. Without this a killed core leaves gigabytes of model in memory with nobody to unload it.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

import psutil

log = logging.getLogger("timmy.recovery")

KEEP_S = 30 * 60          # older conversations are not picked up again
MAX_STEPS = 12


def _write_private(path: Path, obj: Any) -> None:
    """Atomic, 0600: a crash halfway leaves the old file, never half a new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


class SessionStore:
    """Conversation + running request on disk. Every method survives a broken disk or file: recovery is a bonus."""

    def __init__(self, path: Path, keep_s: float = KEEP_S, clock=time.time):
        self.path, self.keep_s, self.clock = Path(path), keep_s, clock
        self._history: list[dict] = []
        self._running: dict | None = None

    def load(self) -> tuple[list[dict], dict | None]:
        """(history to continue with, the request the last core died in or None)."""
        try:
            d = json.loads(self.path.read_text())
            fresh = 0 <= self.clock() - float(d["at"]) <= self.keep_s
            turns = [{"role": t["role"], "content": t["content"]} for t in d.get("history") or []
                     if t.get("role") in ("user", "assistant") and isinstance(t.get("content"), str)]
            running = d.get("running")
            if running is not None:
                running = {"text": str(running["text"]), "steps": [str(s) for s in running.get("steps") or []]}
        except FileNotFoundError:
            return [], None
        except Exception as e:
            log.warning("ignoring unreadable %s: %r", self.path, e)
            return [], None
        if not fresh:
            self.forget()
            return [], None
        if running is not None:
            did = f" Steps I had started: {', '.join(running['steps'])}." if running["steps"] else ""
            turns += [{"role": "user", "content": running["text"]},
                      {"role": "assistant", "content": "I crashed before finishing this, so it may be half done." + did
                       + " I have not tried it again."}]
        self._history = turns
        self._save()
        return list(turns), running

    def begin(self, text: str) -> None:
        self._running = {"text": text, "steps": []}
        self._save()

    def step(self, tool: str) -> None:
        if self._running is not None and len(self._running["steps"]) < MAX_STEPS:
            self._running["steps"].append(tool)
            self._save()

    def end(self, history: list[dict]) -> None:
        self._running, self._history = None, list(history)
        self._save()

    def forget(self) -> None:
        self._history, self._running = [], None
        try:
            self.path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not remove %s: %r", self.path, e)

    def _save(self) -> None:
        from .safety.audit import redact
        try:
            run = self._running and {"text": redact(self._running["text"]), "steps": self._running["steps"]}
            _write_private(self.path, {"at": self.clock(), "running": run, "history": [
                {"role": t["role"], "content": redact(str(t["content"]))} for t in self._history]})
        except Exception as e:
            log.warning("could not save %s: %r", self.path, e)


# ---------- helper processes ----------

def _started(pid: int) -> float | None:
    try:
        p = psutil.Process(pid)
        return None if p.status() == psutil.STATUS_ZOMBIE else p.create_time()
    except psutil.Error:
        return None


def _same(rec: dict) -> bool:
    """Is this pid still the process we wrote down? (Pids get reused; the start time tells them apart.)"""
    s = _started(int(rec["pid"]))
    return s is not None and abs(s - float(rec["started"])) < 0.01


def _file(run_dir: Path, owner: int) -> Path:
    return Path(run_dir) / "children" / f"{owner}.json"


def note_child(run_dir: Path, pid: int, kind: str, *, group: bool) -> None:
    """Remember a helper process this core started. group: it leads its own process group (router + workers)."""
    try:
        f, me = _file(run_dir, os.getpid()), os.getpid()
        kids = json.loads(f.read_text())["children"] if f.exists() else []
        kids = [k for k in kids if _same(k)]
        kids.append({"pid": pid, "started": _started(pid) or time.time(), "kind": kind, "group": group})
        _write_private(f, {"owner": {"pid": me, "started": _started(me)}, "children": kids})
    except Exception as e:
        log.warning("could not note child %s: %r", pid, e)


def drop_child(run_dir: Path, pid: int) -> None:
    try:
        f = _file(run_dir, os.getpid())
        if not f.exists():
            return
        d = json.loads(f.read_text())
        d["children"] = [k for k in d["children"] if int(k["pid"]) != pid]
        _write_private(f, d) if d["children"] else f.unlink(missing_ok=True)
    except Exception as e:
        log.warning("could not drop child %s: %r", pid, e)


def _members(rec: dict) -> list[psutil.Process]:
    """The recorded process, plus what is left of its group even if the leader itself is gone."""
    out = []
    pid, t0 = int(rec["pid"]), float(rec["started"])
    if _same(rec):
        out.append(psutil.Process(pid))
    if rec.get("group"):
        for p in psutil.process_iter(["pid"]):
            try:
                if p.pid != pid and os.getpgid(p.pid) == pid and p.create_time() >= t0 and p.uids().real == os.getuid():
                    out.append(p)
            except (psutil.Error, OSError):
                continue
    return out


def reap_orphans(run_dir: Path, grace_s: float = 3.0) -> list[str]:
    """Stop helpers whose core is dead. A living core's helpers are never touched. Returns what was stopped."""
    stopped: list[str] = []
    for f in sorted((Path(run_dir) / "children").glob("*.json")):
        try:
            d = json.loads(f.read_text())
            if _same(d["owner"]):
                continue
            for rec in d["children"]:
                procs = _members(rec)
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    for p in procs:
                        try:
                            p.send_signal(sig)      # psutil re-checks the start time first
                        except psutil.Error:
                            pass
                    _, procs = psutil.wait_procs(procs, timeout=grace_s)
                    if not procs:
                        break
                else:
                    log.warning("orphan %s %s would not stop", rec["kind"], rec["pid"])
                    continue
                stopped.append(f"{rec['kind']} {rec['pid']}")
            f.unlink(missing_ok=True)
        except Exception as e:
            log.warning("could not check %s: %r", f, e)
    if stopped:
        log.info("stopped helpers left by a dead core: %s", ", ".join(stopped))
    return stopped
