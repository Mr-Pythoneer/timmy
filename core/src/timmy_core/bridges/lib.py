"""What every app bridge shares: running fixed scripts and programs safely, and where files may go."""
from __future__ import annotations

import json
import os
import plistlib
import re
import signal
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

LONGEST = 55                    # seconds; Timmy gives up on a call after 60, and nothing may go on behind its back
CAP = 5500                      # characters of one answer; the model has little room
_APP_DIRS = ("/Applications", "~/Applications", "/System/Applications", "/System/Applications/Utilities", "/Applications/Utilities",
             "/System/Library/CoreServices")


class BridgeError(Exception):
    """Something the user should hear, in plain words."""


class Bridge:
    """One app. `about` goes on top of the app's drawer: when to use which tool, in two or three short lines.
    `keep_open`: don't quit the app after the task (music should keep playing)."""

    def __init__(self, app: str, bundle: str, about: str, *, keep_open: bool = False):
        self.app, self.bundle, self.about, self.keep_open = app, bundle, about.strip(), keep_open
        self.tools: dict[str, tuple[Callable[..., Any], int]] = {}

    def tool(self, tier: int) -> Callable:
        """0 reads, 1 small and easily undone (play, open), 2 changes things (asks unless trusted), 3 sends, posts,
        deletes for good or can't be taken back (always asks)."""
        assert tier in (0, 1, 2, 3)

        def add(fn: Callable) -> Callable:
            assert fn.__doc__, f"{fn.__name__} needs a docstring: it's what the model reads"
            self.tools[fn.__name__] = (fn, tier)
            return fn
        return add

    @property
    def tiers(self) -> dict[str, int]:
        return {n: t for n, (_, t) in self.tools.items()}

    def serve(self) -> None:
        import functools

        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError
        server = MCPServer(f"timmy-{self.app.lower().replace(' ', '-')}", log_level="WARNING")
        said: list[str] = []
        for name, (fn, _) in self.tools.items():
            @functools.wraps(fn)
            def call(*a: Any, _fn: Callable = fn, **k: Any) -> str:
                try:
                    return clip(_fn(*a, **k))
                except BridgeError as e:        # any other error's text is hidden by the MCP library; this one is for the user
                    said.append(str(e))
                    raise ToolError(clip(e) + ("" if said.count(str(e)) < 2 else
                                    " (The same answer again: trying once more won't help. Tell the user this.)")) from None
            call.__annotations__ = {**fn.__annotations__, "return": str}
            server.add_tool(call, name=name, structured_output=False)
        server.run("stdio")

    # ---- the app itself
    @property
    def path(self) -> Path:
        for d in _APP_DIRS:
            p = Path(d).expanduser() / f"{self.app}.app"
            if p.exists():
                return p
        raise BridgeError(f"{self.app} isn't installed.")

    def running(self) -> bool:
        """Without starting it and without asking for any permission."""
        r = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", "bundleid", "-app", self.bundle], capture_output=True, text=True, timeout=5)
        return self.bundle in r.stdout

    def launch(self) -> None:
        """Start it hidden and behind everything, so nothing pops up in front of the user."""
        if self.running():
            return
        subprocess.run(["/usr/bin/open", "-g", "-j", "-b", self.bundle], capture_output=True, timeout=20)
        for _ in range(40):
            if self.running():
                time.sleep(0.5)
                return
            time.sleep(0.25)
        raise BridgeError(f"{self.app} didn't start.")

    def osa(self, body: str, *args: Any, launch: bool = False, timeout: float = 25) -> str:
        """Run `body` inside `tell application id "…"`. Never format values into `body`: pass them as args and use
        `item 1 of argv` (always text; `(item 1 of argv) as integer` for numbers)."""
        if not self.running():
            if not launch:
                raise BridgeError(f"{self.app} isn't open.")
            self.launch()
        return osascript(f'on run argv\ntell application id "{self.bundle}"\n{body}\nend tell\nend run', *args, timeout=timeout, app=self.app)


def clip(x: Any) -> str:
    s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, default=str)
    s = s.strip() or "(nothing)"
    return s if len(s) <= CAP else s[:CAP] + f"\n[… {len(s) - CAP} more characters]"


def osascript(script: str, *args: Any, timeout: float = 25, app: str = "The app") -> str:
    out, err, code = _exec(["/usr/bin/osascript", "-", *[str(a) for a in args]], stdin=script, timeout=timeout)
    if code is None:
        raise BridgeError(f"{app} didn't answer within {min(timeout, LONGEST):.0f} s.")
    if code:
        if "-1743" in err:
            raise BridgeError(f"macOS doesn't let Timmy control {app} yet. The user can allow it in System Settings → "
                              "Privacy & Security → Automation.")
        m = re.search(r"execution error: (.*?)(?: \((-?\d+)\))?$", err.strip(), re.S)
        raise BridgeError(f"{app}: {(m.group(1) if m else err.strip())[:300]}")
    return out.rstrip("\n")


def run(argv: list[Any], *, timeout: float = 60, cwd: Path | None = None, ok: tuple[int, ...] = (0,)) -> str:
    """Run a program (no shell). argv[0] is a full path. Returns what it printed; BridgeError if it failed.
    Values from the model must not be read as options: check them, or put "--" before them if the program knows it."""
    argv = [str(a) for a in argv]
    if not os.path.isabs(argv[0]) or not os.path.exists(argv[0]):
        raise BridgeError(f"{Path(argv[0]).name} isn't there.")
    out, err, code = _exec(argv, timeout=timeout, cwd=cwd)
    if code is None:
        raise BridgeError(f"{Path(argv[0]).name} didn't finish within {min(timeout, LONGEST):.0f} s, so it was stopped.")
    if code not in ok:
        raise BridgeError(f"{Path(argv[0]).name} failed ({code}): {(err.strip() or out.strip())[-600:]}")
    return out if out.strip() else err


def _exec(argv: list[str], *, stdin: str | None = None, timeout: float, cwd: Path | None = None) -> tuple[str, str, int | None]:
    env = {k: v for k, v in os.environ.items() if not re.search(r"TOKEN|SECRET|PASSWORD|_KEY$", k)}
    timeout = min(timeout, LONGEST)
    p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, errors="replace", cwd=cwd or workspace(), env=env, start_new_session=True)
    try:
        out, err = p.communicate(stdin, timeout=timeout)
        return out, err, p.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)       # only what we started, with its children
        except ProcessLookupError:
            pass
        p.communicate()
        return "", "", None


# ---------------------------------------------------------------- files
def workspace() -> Path:
    p = Path(os.environ.get("TIMMY_WORKSPACE") or "~/timmy-workspace").expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


_policy: Any = None


def _blocked(p: Path) -> bool:
    global _policy
    if _policy is None:
        from ..config import load_config
        from ..safety.policy import Policy
        _policy = Policy(load_config(), workspace=workspace())
    return _policy.is_blocked_read(p)


def in_path(path: str, *suffixes: str, folder: bool = False) -> Path:
    """An existing file (or folder) to read. Relative paths are in the workspace. Protected places are refused."""
    p = Path(str(path)).expanduser()
    p = p if p.is_absolute() else workspace() / p
    real = p.resolve()
    if _blocked(p) or _blocked(real):
        raise BridgeError(f"{p} is protected, Timmy never touches it.")
    if not (real.is_dir() if folder else real.is_file()):
        raise BridgeError(f"There is no {'folder' if folder else 'file'} {p}.")
    if suffixes and real.suffix.lower() not in suffixes:
        raise BridgeError(f"{p.name} isn't one of: {', '.join(suffixes)}.")
    return real


def out_path(path: str, suffix: str) -> Path:
    """Where a new file goes: always inside the workspace, never over an existing file."""
    ws = workspace()
    p = Path(str(path)).expanduser()
    p = p if p.is_absolute() else ws / p
    if p.suffix.lower() != suffix:
        p = p.with_name(p.name + suffix)
    p = p.parent.resolve() / p.name
    if not p.is_relative_to(ws) or _blocked(p):
        raise BridgeError(f"New files go in the workspace ({ws}). Give a name or a path inside it.")
    if os.path.lexists(p):
        raise BridgeError(f"{p.name} already exists. Pick another name.")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def made(p: Path) -> str:
    """Proof that a file was really made; use it as the answer of a tool that makes one."""
    if not p.is_file() or not p.stat().st_size:
        raise BridgeError(f"No file came out ({p.name}).")
    return f"Made {p} ({p.stat().st_size:,} bytes)."


# ---------------------------------------------------------------- other ways in
def http_json(url: str, body: dict | None = None, *, timeout: float = 10, app: str = "The app") -> Any:
    """Talk to an app's own server on this Mac. Only 127.0.0.1."""
    if not re.match(r"http://(127\.0\.0\.1|localhost):\d+/", url):
        raise BridgeError("Bridges only talk to this Mac.")
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read(5_000_000).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        raise BridgeError(f"{app} isn't answering on this Mac ({getattr(e, 'reason', e)}).") from None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def sqlite_rows(db: Path, sql: str, params: tuple = ()) -> list[tuple]:
    """Read an app's database, read-only: nothing can be changed, also not by accident."""
    if not Path(db).is_file():
        raise BridgeError(f"There is no {Path(db).name} yet.")
    try:
        con = sqlite3.connect(f"file:{urllib.request.quote(str(db))}?mode=ro", uri=True, timeout=5)
        try:
            return con.execute(sql, params).fetchmany(500)
        finally:
            con.close()
    except sqlite3.Error as e:
        raise BridgeError(f"Couldn't read {Path(db).name}: {e}") from None


def plist(path: Path) -> dict:
    with open(path, "rb") as f:
        return plistlib.load(f)


def limit(n: int, top: int = 50) -> int:
    return max(1, min(int(n), top))
