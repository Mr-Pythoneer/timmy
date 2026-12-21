"""D-39: Timmy's apps stay in the background, the user's app keeps the front, and typing never lands in the
user's window. No real app is opened or activated here."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from timmy_core.agent.focus import Focus, asked_to_see
from timmy_core.tools import get_tool
from timmy_core.tools.base import ToolContext

GAME, MAIL, CHROME = ("com.roblox.RobloxPlayer", "Roblox"), ("com.apple.mail", "Mail"), ("org.chromium.Chromium", "Chromium")


class World:
    """The front app, and a bridge that can change it."""
    def __init__(self, idle=60.0, works=True):
        self.front, self.idle, self.works = GAME, idle, works
        self.apps = {b: {"name": n, "pid": 1} for b, n in (GAME, MAIL, CHROME)}
        self.activated, self.sent = [], []

    async def call(self, method, **kw):
        assert method == "activate_app"
        self.activated.append(kw["bundle_id"])
        if self.works:
            self.front = (kw["bundle_id"], self.apps[kw["bundle_id"]]["name"])
        return {"asked": self.works}

    async def user_idle_s(self):
        return self.idle

    async def input_type(self, text):
        self.sent.append((self.front[1], text))
        return {"done": True}


def make(w, request="check my email", **apps):
    cfg = type("C", (), {"data": {"apps": apps}})()
    f = Focus(cfg, front_fn=lambda: w.front, lister=lambda: w.apps)
    f.bridge = w
    f.begin(request)
    return f


@pytest.mark.parametrize("req,name,want", [
    ("open Spotify and play some lofi", "Spotify", True),
    ("show me my Notes", "Notes", True),
    ("switch to Word", "Microsoft Word", True),
    ("open youtube in safari", "Safari", True),
    ("check my mail", "Mail", False),
    ("open the report and email it with Mail later", "Notes", False),
    ("what's on my calendar", "Calendar", False),
    ("open Notesnook", "Notes", False),
])
def test_asked_to_see(req, name, want):
    assert asked_to_see(req, name) is want


async def test_app_that_jumps_forward_is_sent_back():
    w = World()
    f = make(w)
    f.note_call("open_app", {"name": "Mail"})
    w.front = MAIL
    f.after_call()
    await asyncio.sleep(0.4)
    assert w.front == GAME and w.activated == [GAME[0]]
    await f.finish()


async def test_user_switching_apps_is_left_alone():
    w = World()
    w.apps["com.apple.Safari"] = {"name": "Safari", "pid": 1}
    f = make(w)
    f.note_call("open_app", {"name": "Mail"})
    w.front = ("com.apple.Safari", "Safari")
    await f.finish()
    assert w.activated == []


async def test_app_the_user_already_had_in_front_stays():
    w = World()
    w.front = MAIL
    f = make(w)
    f.note_call("applescript", {"script": 'tell application "Mail" to count messages of inbox'})
    await f.finish()
    assert w.activated == []


async def test_browser_goes_back_but_not_during_a_takeover():
    w = World()
    f = make(w, "what's the weather")
    f.note_call("browser_open", {"url": "https://example.com"})
    w.front = CHROME
    f.takeover = lambda: True
    assert await f.restore() is False and w.front == CHROME
    f.takeover = lambda: False
    assert await f.restore() is True and w.front == GAME


async def ctx_type(w, f, tmp_path):
    ctx = ToolContext(cfg=None, policy=None, audit=None, workspace=tmp_path, bridge=w, extras={"focus": f})
    return await get_tool("input_type").run({"text": "hello"}, ctx)


async def test_typing_goes_to_timmys_app_then_the_front_comes_back(tmp_path):
    w = World()
    f = make(w)
    f.note_call("open_app", {"name": "Mail"})
    f.target = "Mail"
    assert (await ctx_type(w, f, tmp_path)).ok
    assert w.sent == [("Mail", "hello")]
    await f.finish()
    assert w.front == GAME


@pytest.mark.parametrize("idle,works", [(0.2, True), (60, False)])
async def test_never_types_into_the_users_window(tmp_path, idle, works):
    """The user is busy, or the app won't come forward: nothing is typed."""
    w = World(idle=idle, works=works)
    f = make(w)
    f.note_call("open_app", {"name": "Mail"})
    f.target = "Mail"
    res = await ctx_type(w, f, tmp_path)
    assert not res.ok and "nothing was sent" in res.output and w.sent == [] and w.front == GAME


def test_activate_becomes_launch_unless_needed():
    f = make(World())
    assert f.script('tell application "Mail" to activate') == 'tell application "Mail" to launch'
    assert f.target == "Mail"
    s = 'tell application "Notes"\n  activate\n  make new note\nend tell'
    assert f.script(s) == s.replace("activate", "launch")
    assert f.script("Application('Notes').activate()") == "Application('Notes').launch()"
    keys = 'tell application "Mail" to activate\ntell application "System Events" to keystroke "n"'
    assert f.script(keys) == keys
    said = 'display dialog "please activate it"'
    assert f.script(said) == said
    assert make(World(), "open Mail").script('tell application "Mail" to activate').endswith("activate")
    assert make(World(), background=False).script('tell application "Mail" to activate').endswith("activate")


async def test_open_uses_background_flag(tmp_path, monkeypatch):
    from timmy_core.tools import system
    seen = []

    async def fake(argv, **kw):
        seen.append(argv)
        return {"exit_code": 0, "timed_out": False, "output": ""}
    monkeypatch.setattr(system, "_run", fake)
    for req, want in (("check my email", ["-g", "-a", "Mail"]), ("open Mail", ["-a", "Mail"])):
        f = make(World(), req)
        ctx = ToolContext(cfg=None, policy=None, audit=None, workspace=tmp_path, extras={"focus": f})
        assert (await system.OpenApp().run({"name": "Mail"}, ctx)).ok
        assert seen[-1][1:] == want and f.target == "Mail"


async def test_shell_open_runs_in_background(tmp_path):
    """The shell's `open` is wrapped; checked by asking zsh what `open` is, without opening anything."""
    f = make(World())
    ctx = ToolContext(cfg=None, policy=None, audit=None, workspace=Path(tmp_path), extras={"focus": f})
    res = await get_tool("run_shell").run({"command": "whence -f open"}, ctx)
    assert "/usr/bin/open -g" in res.output


def test_session_reads_the_real_takeover_flag():
    """The takeover check must use an attribute BrowserSession really has: a typo would hide the login window."""
    import inspect
    from timmy_core.browser.session import BrowserSession
    from timmy_core.session import TimmySession
    attr = re.search(r'getattr\(self\.browser\(\), "(\w+)"', inspect.getsource(TimmySession._tool_ctx)).group(1)
    assert hasattr(BrowserSession, attr) or f"self.{attr} =" in inspect.getsource(BrowserSession) \
        or f"self.{attr}:" in inspect.getsource(BrowserSession)
