"""Quit the apps Timmy opened for a task, once the task is done (user request 2026-12-21: "timmy opens like a
bunch of apps to run his scripts and stuff, can u make him quit all the stuff after hes done?").

An app is quit only if ALL of these hold:
  - it was NOT running when the task started (anything the user had open is never touched);
  - one of Timmy's tool calls in the task named it (AppleScript `tell application "Mail"`, `open -a`, open_app,
    a bundle id), so an app the user opened by hand meanwhile is left alone;
  - the user didn't ask for it ("open Spotify and play…", "show me Notes") — those stay open;
  - it isn't the frontmost app when the cleanup runs (the user may have started using it);
  - it isn't on the keep list (Finder, Timmy, Claude, terminals, its own Chromium, config `apps.keep_open`).
Quitting is the polite kind (like ⌘Q): an app with unsaved work asks first. Never a force quit.
It runs `apps.quit_delay_s` (5 s) after the reply, in the background; a new request postpones it and carries the
list over, so an app Timmy opened in the last task still counts as Timmy's.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from typing import Any, Callable

KEEP_ALWAYS = {
    "com.apple.finder", "io.github.mrpythoneer.timmy", "com.anthropic.claudefordesktop", "com.apple.Terminal",
    "com.googlecode.iterm2", "com.apple.dock", "com.apple.systemuiserver", "com.apple.loginwindow",
    "org.chromium.Chromium", "com.google.chrome.for.testing", "com.apple.systemevents",
    "com.apple.ScriptEditor2", "com.apple.controlcenter", "com.apple.notificationcenterui",
}
_OPEN_VERB = re.compile(r"\b(open|launch|start|show|bring up|pull up|switch to|go to|play|put on|use)\b", re.I)


def running_apps() -> dict[str, dict]:
    """Foreground (Dock) apps: bundle id -> {name, pid}. ~70 ms via lsappinfo; {} if it fails."""
    try:
        out = subprocess.run(["lsappinfo", "list"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return {}
    apps: dict[str, dict] = {}
    for block in re.split(r"\n\s*\d+\) ", "\n" + out):
        m_name = re.match(r'"([^"]*)"', block)
        m_bid = re.search(r'bundleID="([^"]+)"', block)
        m_pid = re.search(r"pid = (\d+)", block)
        if m_name and m_bid and m_pid and 'type="Foreground"' in block:
            apps[m_bid.group(1)] = {"name": m_name.group(1), "pid": int(m_pid.group(1))}
    return apps


def frontmost_bundle() -> str | None:
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=3).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "bundleid", asn], capture_output=True, text=True,
                             timeout=3).stdout
        m = re.search(r'"CFBundleIdentifier"="([^"]+)"', out)
        return m.group(1) if m else None
    except Exception:
        return None


BRIDGE_SOCK = os.path.expanduser("~/.timmy/run/bridge.sock")


def _bridge_quit(bundle_id: str, sock_path: str = BRIDGE_SOCK) -> bool | None:
    """Ask Timmy.app to quit it (NSRunningApplication.terminate, like ⌘Q; needs no Automation permission).
    None when the app isn't reachable."""
    import socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(sock_path)
            s.sendall(json.dumps({"v": 1, "id": 1, "method": "quit_app", "params": {"bundle_id": bundle_id}}).encode()
                      + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        msg = json.loads(buf or b"{}")
        if msg.get("ok"):
            return int((msg.get("result") or {}).get("asked", 0)) > 0
        return None if (msg.get("error") or {}).get("code") == "bad_request" else False
    except Exception:
        return None


def quit_app(bundle_id: str) -> bool:
    """Polite quit (like ⌘Q): through Timmy.app if it's running, else an Apple Event. Returns whether asked."""
    if not re.fullmatch(r"[A-Za-z0-9.\-_]+", bundle_id):
        return False
    via_app = _bridge_quit(bundle_id)
    if via_app is not None:
        return via_app
    try:
        r = subprocess.run(["osascript", "-e", f'tell application id "{bundle_id}" to quit'],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False


def _names(name: str) -> list[str]:
    base = re.sub(r"\.app$", "", name, flags=re.I).strip()
    out = {base.lower()}
    for pre in ("microsoft ", "google ", "apple "):
        if base.lower().startswith(pre):
            out.add(base.lower()[len(pre):])
    return [n for n in out if len(n) >= 3]


def mentioned(text: str, name: str, bundle_id: str = "") -> bool:
    low = text.lower()
    if bundle_id and bundle_id.lower() in low:
        return True
    return any(re.search(r"(?<![\w])" + re.escape(n) + r"(?![\w])", low) for n in _names(name))


class AppCleanup:
    def __init__(self, cfg: Any, emit: Callable[..., None], audit: Any = None, *,
                 lister: Callable[[], dict] = running_apps, front: Callable[[], str | None] = frontmost_bundle,
                 quitter: Callable[[str], bool] = quit_app):
        a = ((getattr(cfg, "data", None) or {}).get("apps") or {}) if cfg is not None else {}
        self.enabled = bool(a.get("quit_after_task", True))
        if quitter is quit_app and "PYTEST_CURRENT_TEST" in os.environ:
            self.enabled = False      # tests must never quit the user's real apps (they inject fakes instead)
        self.delay_s = float(a.get("quit_delay_s", 5))
        self.keep = KEEP_ALWAYS | {str(x) for x in (a.get("keep_open") or [])}
        self.emit, self.audit = emit, audit
        self.lister, self.front, self.quitter = lister, front, quitter
        self.before: dict[str, dict] = {}
        self.calls: list[str] = []
        self.carry: dict[str, dict] = {}          # Timmy's apps from a task whose cleanup was postponed
        self._task: asyncio.Task | None = None

    def begin(self) -> None:
        if not self.enabled:
            return
        if self._task is not None and not self._task.done():
            self._task.cancel()                    # a new request: postpone, keep the list
        self._task = None
        now = self.lister()
        self.before = {b: v for b, v in now.items() if b not in self.carry}
        self.calls = []

    def note_call(self, tool: str, args: Any) -> None:
        if tool.startswith("mcp__app-"):           # an app bridge: its tools never say which app they start
            from ..bridges import by_drawer, load
            name = by_drawer().get(tool.split("__")[1])
            if name is not None and not load(name).keep_open:
                self.calls.append(load(name).bundle)
            return                                 # words in its arguments aren't apps Timmy opened
        try:
            self.calls.append(f"{tool} {json.dumps(args, default=str)[:4000]}")
        except Exception:
            pass

    kept: Callable[[], set[str]] = staticmethod(lambda: set())      # apps the user goes on in (Focus.keep)

    def candidates(self, request: str) -> dict[str, dict]:
        now = self.lister()
        calls = "\n".join(self.calls)
        out = dict(self.carry)
        for bid, info in now.items():
            if bid in self.before or bid in self.keep or bid in out:
                continue
            if mentioned(calls, info["name"], bid):
                out[bid] = info
        asked = _OPEN_VERB.search(request or "")
        return {b: v for b, v in out.items()
                if b in now and b not in self.keep and v["name"].casefold() not in self.kept() and not (asked and mentioned(request, v["name"], b))}

    def finish(self, request: str) -> list[str]:
        """Call after the task. Schedules the quit; returns the app names it will quit."""
        if not self.enabled:
            return []
        cands = self.candidates(request)
        self.carry = cands
        if not cands:
            return []
        self._task = asyncio.ensure_future(self._quit_later(cands))
        return [v["name"] for v in cands.values()]

    async def _quit_later(self, cands: dict[str, dict]) -> None:
        await asyncio.sleep(self.delay_s)
        front = await asyncio.to_thread(self.front)
        quit_, kept = [], []
        for bid, info in cands.items():
            if bid == front:
                kept.append(info["name"])          # the user is using it now
                continue
            if await asyncio.to_thread(self.quitter, bid):
                quit_.append(info["name"])
        self.carry = {}
        if quit_ or kept:
            self.emit("apps_quit", apps=quit_, kept_frontmost=kept)
            try:
                if self.audit is not None:
                    self.audit.write(kind="apps_quit", summary=f"quit {', '.join(quit_) or 'nothing'}"
                                     + (f"; kept {', '.join(kept)} (in front)" if kept else ""))
            except Exception:
                pass

    async def flush_now(self) -> None:
        """Shutdown: quit right away instead of waiting."""
        t = self._task
        if t is not None and not t.done():
            t.cancel()
            if self.carry:
                self.delay_s = 0
                await self._quit_later(self.carry)
