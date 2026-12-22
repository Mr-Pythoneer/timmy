"""Timmy works in the background: apps it opens or uses don't come to the front (user request 2026-12-21: "make all
the apps that timmy uses and opens run in the background"; D-39).

- Apps open with `open -g`; AppleScript `activate` becomes `launch`; `window_manage focus` only notes the app.
- Exception: the user asked to SEE it ("open Spotify", "show me Notes", "switch to Word").
- Keystrokes and clicks go to whatever is in front, so they are the one thing that can't stay in the background.
  Before one, the app Timmy means is brought forward, but only if the user isn't typing or clicking right now. If
  that fails, nothing is sent: better no typing than typing into the user's window.
- An app may still jump forward by itself. Timmy then puts the user's app back in front, but only when the app in
  front is one of Timmy's; if the user switched, that's left alone. A takeover window is never sent back.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from typing import Any, Callable

from .app_cleanup import mentioned, running_apps

TIMMY = "io.github.mrpythoneer.timmy"      # its bar and panel can be "in front" while you type to it
CHROMIUM = {"org.chromium.Chromium", "com.google.chrome.for.testing"}
USER_ACTIVE_S = 1.5            # same window as Timmy.app's own input check
WATCH_S, WATCH_EVERY_S = 3.0, 0.25
_SHOW = (r"\b(?:open|launch|start|show|bring|pull|switch|go|focus|jump)\b(?:\s+(?:up|me|to|over|on|back|the|my|a|new|"
         r"app|window|page|site|website|please))*\s+")
_NEEDS_FRONT = re.compile(r"\bkeystroke\b|\bkey\s+(?:code|down)\b|\bclick\s+at\b|\.(?:keystroke|keyCode)\s*\(", re.I)
_AS_TELL_ACTIVATE = re.compile(r'(\btell\s+app(?:lication)?\s+(?:id\s+)?"[^"\n]+"\s+to\s+)activate\b', re.I)
_AS_LINE_ACTIVATE = re.compile(r"(?im)^([ \t]*)activate[ \t]*$")
_JS_ACTIVATE = re.compile(r"\.activate\s*\(\s*\)")
_TELL_APP = re.compile(r'application\s+(?:id\s+)?"([^"\n]+)"|Application\(\s*["\']([^"\'\n]+)', re.I)


def front() -> tuple[str, str] | None:
    """(bundle id, name) of the app in front. ~10 ms."""
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=3).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "bundleid,name", asn], capture_output=True, text=True,
                             timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    bid = re.search(r'"CFBundleIdentifier"\s*=\s*"([^"]+)"', out)
    name = re.search(r'"(?:LSDisplayName|name)"\s*=\s*"([^"]+)"', out)
    return (bid.group(1), name.group(1) if name else "") if bid else None


def asked_to_see(request: str, name: str) -> bool:
    """"open Spotify", "show me my Notes" -> True; "check my Mail" -> False."""
    base = re.sub(r"\.app$", "", name.strip(), flags=re.I)
    names = {base, re.sub(r"^(?:microsoft|google|apple)\s+", "", base, flags=re.I)}
    alt = "|".join(re.escape(n) for n in names if len(n) >= 2)
    if not alt:
        return False
    name_rx = rf"(?:microsoft\s+|google\s+|apple\s+)?(?:{alt})(?!\w)"
    return bool(re.search(_SHOW + name_rx, request or "", re.I)
                or re.search(rf"\b(?:open|launch|pull\s+up|bring\s+up)\s+(?:\S+\s+){{1,6}}(?:in|with)\s+(?:my\s+)?{name_rx}",
                             request or "", re.I))


def asked_to_open_something(request: str) -> bool:
    return bool(re.search(r"\b(?:open|launch|show|bring up|pull up|go to|play)\b", request or "", re.I))


def needs_front(script: str) -> bool:
    return bool(_NEEDS_FRONT.search(script))


class Focus:
    def __init__(self, cfg: Any = None, *, front_fn: Callable = front, lister: Callable = running_apps):
        a = ((getattr(cfg, "data", None) or {}).get("apps") or {}) if cfg is not None else {}
        self.enabled = bool(a.get("background", True))
        if front_fn is front and "PYTEST_CURRENT_TEST" in os.environ:
            self.enabled = False      # tests must never move the user's real windows
        self.front_fn, self.lister = front_fn, lister
        self.bridge: Any = None
        self.takeover: Callable[[], bool] = lambda: False
        self.begin("")

    # ---------- one task ----------
    def begin(self, request: str) -> None:
        self.request = request or ""
        self.home: tuple[str, str] | None = None     # the user's app
        self.target: str | None = None               # the app Timmy is working in, by name
        self.calls: list[str] = []
        self.hold = False                            # typing needs an app in front until the task ends
        self.kept: set[str] = set()                  # apps opened for the user to look at, by lower-case name
        self._watch: asyncio.Task | None = None

    def wants(self, name: str) -> bool:
        """Should this app come to the front?"""
        return not self.enabled or name.casefold() in self.kept or asked_to_see(self.request, name)

    def keep(self, name: str) -> None:
        """The user goes on in this app: don't send it back, and don't quit it after the task."""
        self.kept.add(name.casefold())

    def note_call(self, tool: str, args: Any) -> None:
        """Before a tool runs: remember which app the user is in, and which app the call names."""
        if not self.enabled:
            return
        f = self.front_fn()
        if f and f[0] != TIMMY and not self._mine(f):
            self.home = f
        self.calls.append(f"{tool} {json.dumps(args, default=str)[:4000]}")

    def after_call(self) -> None:
        """After a tool: for a few seconds, undo an app jumping to the front by itself."""
        if self.enabled and not self.hold and (self._watch is None or self._watch.done()):
            self._watch = asyncio.ensure_future(self._watch_front())

    async def finish(self) -> None:
        """Task over: give the front back if Timmy's app has it."""
        w, self._watch = self._watch, None
        if w is not None:
            w.cancel()
        self.hold = False
        if self.enabled:
            await self.restore()

    # ---------- the front app ----------
    def _mine(self, f: tuple[str, str]) -> bool:
        bid, name = f
        if self.home and bid == self.home[0]:
            return False
        return bid in CHROMIUM or mentioned("\n".join(self.calls), name, bid)

    async def restore(self) -> bool:
        f = await asyncio.to_thread(self.front_fn)
        if not f or not self.home or f[0] == self.home[0] or not self._mine(f) or self.wants(f[1]):
            return False
        if f[0] in CHROMIUM and self.takeover():
            return False
        return await self._activate(self.home[0])

    async def _watch_front(self) -> None:
        for _ in range(int(WATCH_S / WATCH_EVERY_S)):
            await asyncio.sleep(WATCH_EVERY_S)
            if self.hold:
                return
            await self.restore()

    async def _activate(self, bundle_id: str) -> bool:
        try:
            r = await self.bridge.call("activate_app", bundle_id=bundle_id)
            return bool(r.get("asked"))
        except Exception:       # no bridge, or an older Timmy.app: leave the windows as they are
            return False

    async def before_input(self) -> str | None:
        """Before keys or clicks: get Timmy's app in front. Returns an error for the model, or None to go ahead."""
        if not self.enabled or not self.target:
            return None
        bid = next((b for b, v in (await asyncio.to_thread(self.lister)).items()
                    if self.target in (b, v["name"]) or mentioned(self.target, v["name"], b)), None)
        if bid is None:
            return f"{self.target} isn't running, so nothing was sent. Open it first with open_app."
        f = await asyncio.to_thread(self.front_fn)
        if f and f[0] == bid:
            self.hold = True
            return None
        try:
            idle = float(await self.bridge.user_idle_s())
        except Exception:
            idle = 0.0
        if idle < USER_ACTIVE_S:
            return ("The user is using the mouse or keyboard right now, so nothing was sent. "
                    "Pause and try again when they stop, or use ui_act, which works in the background.")
        self.hold = True
        await self._activate(bid)
        for _ in range(10):
            f = await asyncio.to_thread(self.front_fn)
            if f and f[0] == bid:
                return None
            await asyncio.sleep(0.1)
        self.hold = False
        return f"Couldn't bring {self.target} to the front, so nothing was sent. Use ui_act instead."

    # ---------- AppleScript ----------
    def script(self, script: str) -> str:
        """`activate` -> `launch` (opens without coming forward), unless the script types or the user asked."""
        m = _TELL_APP.search(script)
        name = (m.group(1) or m.group(2)) if m else ""
        if not self.enabled or needs_front(script) or (name and self.wants(name)):
            return script
        out = _AS_TELL_ACTIVATE.sub(r"\1launch", script)
        out = _AS_LINE_ACTIVATE.sub(r"\1launch", out)
        out = _JS_ACTIVATE.sub(".launch()", out)
        if out != script and name:
            self.target = name        # it may type into this app next
        return out


def focus_of(ctx: Any) -> Focus | None:
    ex = getattr(ctx, "extras", None)
    f = ex.get("focus") if isinstance(ex, dict) else None
    return f if isinstance(f, Focus) and f.enabled else None
