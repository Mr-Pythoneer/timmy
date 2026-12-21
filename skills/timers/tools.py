"""Timers for the timers skill: set_timer, list_timers, cancel_timer (Tier 1: contained, reversible).

A timer is a small detached `/bin/sh` process that sleeps, then shows a notification and plays a sound. They
survive Timmy restarting. State: ~/.timmy/state/timers.json (label, end time, pid). No network, no new deps.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, params

STATE = Path("~/.timmy/state/timers.json").expanduser()
SOUND = "/System/Library/Sounds/Glass.aiff"


def _load() -> list[dict]:
    try:
        items = json.loads(STATE.read_text())
    except Exception:
        return []
    now = time.time()
    return [t for t in items if t.get("ends", 0) > now and _alive(t.get("pid"))]


def _save(items: list[dict]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(items))


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def parse_duration(text: str) -> int | None:
    """'25 minutes', '1h 30m', '90 sec', '1:30' (m:s), '2.5 hours' → seconds."""
    t = str(text or "").lower().strip()
    if re.fullmatch(r"\d+", t):
        return int(t) * 60                       # a bare number means minutes
    m = re.fullmatch(r"(\d+):(\d{2})", t)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    total, found = 0.0, False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(h|hr|hrs|hours?|m|min|mins|minutes?|s|sec|secs|seconds?)\b", t):
        found = True
        n = float(num)
        total += n * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
    return int(total) if found and total > 0 else None


def _say(secs: int) -> str:
    h, rem = divmod(int(secs), 3600)
    m, s = divmod(rem, 60)
    parts = [f"{h} h" if h else "", f"{m} min" if m else "", f"{s} s" if s and not h else ""]
    return " ".join(p for p in parts if p) or "0 s"


class SetTimer(Tool):
    name = "set_timer"
    category = "os"
    description = "Start a timer: duration like '25 minutes', '1h 30m', '90 seconds'. Notifies with a sound when done."
    parameters = params({"duration": {"type": "string"}, "label": {"type": "string", "default": "Timer"}}, ["duration"])

    def tier_hint(self, args, ctx) -> Tier:
        return Tier.CONTAINED

    def plain(self, args) -> str:
        return f"Set a {args.get('duration')} timer ({args.get('label') or 'Timer'})."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        secs = parse_duration(args.get("duration", ""))
        if not secs or secs > 24 * 3600:
            return ToolResult(ok=False, output=f"Couldn't read {args.get('duration')!r} as a duration up to 24 hours.",
                              data={"error": "bad_duration"})
        label = re.sub(r"[^\w .,!?'-]", "", str(args.get("label") or "Timer"))[:60] or "Timer"
        script = (f'display notification "{label} is done" with title "Timmy" sound name "Glass"')
        cmd = f"sleep {secs}; /usr/bin/osascript -e {json.dumps(script)}; /usr/bin/afplay {SOUND}"
        p = subprocess.Popen(["/bin/sh", "-c", cmd], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        items = _load()
        ends = time.time() + secs
        items.append({"label": label, "ends": ends, "pid": p.pid, "seconds": secs})
        _save(items)
        at = time.strftime("%-I:%M %p", time.localtime(ends))
        return ToolResult(ok=True, output=f"Timer set: {label}, {_say(secs)}, done at {at}.",
                          data={"pid": p.pid, "ends": ends})


class ListTimers(Tool):
    name = "list_timers"
    category = "os"
    description = "List running timers and the time left."
    parameters = params({}, [])

    def tier_hint(self, args, ctx) -> Tier:
        return Tier.READ

    def plain(self, args) -> str:
        return "List the running timers."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        items = _load()
        _save(items)
        if not items:
            return ToolResult(ok=True, output="No timers running.")
        now = time.time()
        lines = [f"{i + 1}. {t['label']}: {_say(t['ends'] - now)} left" for i, t in enumerate(items)]
        return ToolResult(ok=True, output="\n".join(lines))


class CancelTimer(Tool):
    name = "cancel_timer"
    category = "os"
    description = "Cancel a timer by its number from list_timers or its label ('all' cancels every timer)."
    parameters = params({"which": {"type": "string"}}, ["which"])

    def tier_hint(self, args, ctx) -> Tier:
        return Tier.CONTAINED

    def plain(self, args) -> str:
        return f"Cancel the timer {args.get('which')!r}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        items = _load()
        w = str(args.get("which") or "").strip().lower()
        if w == "all":
            pick = items
        elif w.isdigit() and 1 <= int(w) <= len(items):
            pick = [items[int(w) - 1]]
        else:
            pick = [t for t in items if w and w in t["label"].lower()]
        for t in pick:
            try:
                os.killpg(int(t["pid"]), signal.SIGTERM)
            except Exception:
                pass
        _save([t for t in items if t not in pick])
        return ToolResult(ok=bool(pick), output=f"Cancelled {len(pick)} timer(s)." if pick else "No timer matches that.")
