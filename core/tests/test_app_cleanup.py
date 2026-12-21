"""D-37: quit only the apps a task opened, that Timmy's tools named, that the user didn't ask for, that aren't
in front; politely; later; never the user's own apps."""
from __future__ import annotations

import asyncio

from timmy_core.agent.app_cleanup import AppCleanup, mentioned, running_apps


class World:
    def __init__(self, apps):
        self.apps = dict(apps)
        self.front = None
        self.quit: list[str] = []

    def lister(self):
        return {b: {"name": n, "pid": 1} for b, n in self.apps.items()}

    def quitter(self, bid):
        self.quit.append(bid)
        self.apps.pop(bid, None)
        return True


def make(world, **apps_cfg):
    events = []
    cfg = type("C", (), {"data": {"apps": {"quit_delay_s": 0.05, **apps_cfg}}})()
    c = AppCleanup(cfg, lambda k, **d: events.append((k, d)), lister=world.lister, front=lambda: world.front,
                   quitter=world.quitter)
    return c, events


async def test_quits_only_what_the_task_opened_and_named():
    w = World({"com.apple.Safari": "Safari", "com.microsoft.Word": "Microsoft Word"})
    c, events = make(w)
    c.begin()
    w.apps.update({"com.apple.mail": "Mail", "com.apple.Notes": "Notes", "com.spotify.client": "Spotify"})
    c.note_call("applescript", {"script": 'tell application "Mail" to get subject of messages 1 thru 5 of inbox'})
    c.note_call("run_shell", {"command": "open -a Notes"})
    # Spotify opened meanwhile by the user, never named by a tool: left alone
    assert sorted(c.finish("check my email")) == ["Mail", "Notes"]
    await asyncio.sleep(0.2)
    assert sorted(w.quit) == ["com.apple.Notes", "com.apple.mail"]
    assert "com.apple.Safari" not in w.quit and "com.microsoft.Word" not in w.quit
    assert events and events[-1][0] == "apps_quit"


async def test_user_had_it_open_already():
    w = World({"com.apple.mail": "Mail"})
    c, _ = make(w)
    c.begin()
    c.note_call("applescript", {"script": 'tell application "Mail" to count messages of inbox'})
    assert c.finish("check my email") == []


async def test_apps_the_user_asked_for_stay_open():
    w = World({})
    c, _ = make(w)
    c.begin()
    w.apps["com.spotify.client"] = "Spotify"
    c.note_call("open_app", {"name": "Spotify"})
    assert c.finish("play some lo fi music on Spotify") == []
    c.begin()
    w.apps["com.apple.iCal"] = "Calendar"
    c.note_call("applescript", {"script": 'tell application "Calendar" to get name of calendars'})
    assert c.finish("what's on my calendar friday") == ["Calendar"]      # a question, not "open Calendar"


async def test_frontmost_is_kept_and_keep_list_respected():
    w = World({})
    c, events = make(w, keep_open=["com.apple.Notes"])
    c.begin()
    w.apps.update({"com.apple.mail": "Mail", "com.apple.Notes": "Notes", "com.apple.finder": "Finder"})
    c.note_call("applescript", {"script": 'tell application "Mail" to … tell application "Notes" … "Finder"'})
    assert c.finish("tidy up") == ["Mail"]
    w.front = "com.apple.mail"                     # the user clicked into Mail meanwhile
    await asyncio.sleep(0.2)
    assert w.quit == [] and events[-1][1]["kept_frontmost"] == ["Mail"]


async def test_new_request_postpones_and_carries_over():
    w = World({})
    c, _ = make(w)
    c.delay_s = 0.3
    c.begin()
    w.apps["com.apple.mail"] = "Mail"
    c.note_call("applescript", {"script": 'tell application "Mail" to count messages'})
    c.finish("check my email")
    c.begin()                                       # next request before the quit: Mail still counts as Timmy's
    assert c.finish("what's my battery at") == ["Mail"]
    await asyncio.sleep(0.5)
    assert w.quit == ["com.apple.mail"]


async def test_disabled_by_config_and_under_pytest_with_real_quitter():
    w = World({})
    c, _ = make(w, quit_after_task=False)
    c.begin()
    w.apps["com.apple.mail"] = "Mail"
    c.note_call("applescript", {"script": 'tell application "Mail"'})
    assert c.finish("x") == []
    assert AppCleanup(None, lambda *a, **k: None).enabled is False       # real quit_app + pytest = off


def test_mentioned_and_lister():
    assert mentioned('tell application "Microsoft Word"', "Microsoft Word")
    assert mentioned("open -a word", "Microsoft Word")
    assert not mentioned("the mailbox", "Mail")
    assert mentioned('tell application id "com.apple.mail"', "Mail", "com.apple.mail")
    apps = running_apps()
    assert isinstance(apps, dict) and all("name" in v for v in apps.values())


def test_bridge_quit_wire_format(tmp_path):
    """quit_app goes to Timmy.app's bridge socket as one NDJSON request; None when the app isn't there."""
    import json
    import socket
    import tempfile
    import threading
    from timmy_core.agent.app_cleanup import _bridge_quit
    d = tempfile.mkdtemp(dir="/tmp")
    path = f"{d}/b.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    seen = {}

    def serve():
        c, _ = srv.accept()
        seen["req"] = json.loads(c.recv(65536))
        c.sendall(json.dumps({"v": 1, "id": 1, "ok": True, "result": {"asked": 1}}).encode() + b"\n")
        c.close()
    t = threading.Thread(target=serve)
    t.start()
    assert _bridge_quit("com.apple.mail", path) is True
    t.join()
    srv.close()
    assert seen["req"]["method"] == "quit_app" and seen["req"]["params"] == {"bundle_id": "com.apple.mail"}
    assert _bridge_quit("com.apple.mail", f"{d}/missing.sock") is None
