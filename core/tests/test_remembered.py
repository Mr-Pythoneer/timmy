""""Always allow" (user request 2026-12-21): remembered rules skip the question, but never for Tier 3, never
after untrusted content, never for catch-all rules; the agent can't edit the list; fs_trash batches."""
from __future__ import annotations

import asyncio
import json

import pytest

from ipc_fakes import FakeReply, make_server, sock_path  # noqa: F401
from timmy_core.config import load_config
from timmy_core.safety.policy import Action, Policy, Proposal, Tier
from timmy_core.safety.remembered import Remembered, rememberable


def _policy(tmp_path, trust=False):
    cfg = load_config(user_path=tmp_path / "none.yaml",
                      overrides={"paths": {"home": str(tmp_path / "th"), "workspace": str(tmp_path / "ws")}})
    (tmp_path / "ws").mkdir(exist_ok=True)
    return Policy(cfg, trust_mode=trust)


def test_rememberable_limits():
    assert rememberable("web.download", 2)
    assert not rememberable("shell.send", 3)
    assert not rememberable("web.download", 2, after_untrusted=True)
    assert not rememberable("fs.trash.library", 2, require_click=True)
    assert not rememberable("tool.unknown", 2) and not rememberable("tool.tier_hint", 1)


def test_remembered_rule_turns_ask_into_allow(tmp_path):
    pol = _policy(tmp_path)
    lib = str(tmp_path / "Library-not-real")
    prop = Proposal("browser_download", {"url": "https://example.com/a.pdf"}, Tier.WIDE)
    d = pol.decide(prop)
    if d.action != Action.ASK:
        pytest.skip(f"browser_download decided {d.action} here")
    assert pol.remembered.add(d.rule, tier=int(d.tier))
    d2 = pol.decide(prop)
    assert d2.action == Action.ALLOW and "always allow" in d2.reason
    # after untrusted content that tried to steer Timmy: asks again
    d3 = pol.decide(Proposal("browser_download", {"url": "https://example.com/a.pdf"}, Tier.WIDE,
                             after_untrusted=True, untrusted_source="web"))
    assert d3.action == Action.ASK


def test_tier3_is_never_remembered(tmp_path):
    pol = _policy(tmp_path, trust=True)
    prop = Proposal("run_shell", {"command": "osascript -e 'tell application \"Messages\" to send \"hi\" to buddy \"x\"'"},
                    Tier.WIDE)
    d = pol.decide(prop)
    assert d.action == Action.ASK and d.tier == Tier.DANGEROUS
    assert not pol.remembered.add(d.rule, tier=int(d.tier), require_click=d.require_click)
    # even a hand-edited file can't make Tier 3 auto
    pol.remembered.path.parent.mkdir(parents=True, exist_ok=True)
    pol.remembered.path.write_text(json.dumps({"v": 1, "rules": {d.rule: {}}}))
    assert pol.decide(prop).action == Action.ASK


def test_agent_cannot_write_the_list(tmp_path):
    pol = _policy(tmp_path, trust=True)
    path = str(pol.remembered.path)
    for prop in (Proposal("fs_write", {"path": path, "content": "{}"}, Tier.WIDE),
                 Proposal("run_shell", {"command": f"echo '{{}}' > {path}"}, Tier.WIDE)):
        assert pol.decide(prop).action == Action.BLOCK, prop


def test_fs_trash_many_paths_is_one_decision(tmp_path):
    pol = _policy(tmp_path, trust=True)
    home_lib = __import__("pathlib").Path.home() / "Library" / "Caches"
    paths = [str(home_lib / "com.example.one"), str(home_lib / "com.example.two")]
    d = pol.decide(Proposal("fs_trash", {"paths": paths}, Tier.WIDE))
    assert d.action == Action.ASK and d.rule == "fs.trash.library"
    pol.remembered.add("fs.trash.library", tier=int(d.tier))
    assert pol.decide(Proposal("fs_trash", {"paths": paths}, Tier.WIDE)).action == Action.ALLOW
    # a blocked path anywhere in the list blocks the whole call
    bad = paths + [str(__import__("pathlib").Path.home() / ".ssh" / "id_rsa")]
    assert pol.decide(Proposal("fs_trash", {"paths": bad}, Tier.WIDE)).action == Action.BLOCK


def test_fs_trash_plain_lists_everything():
    from timmy_core.tools.fs import FsTrash
    txt = FsTrash().plain({"paths": ["/a/b", "/c/d", "/e/f"]})
    assert "3 items" in txt and "/c/d" in txt


async def test_ipc_remember_roundtrip(make_server, sock_path):
    from timmy_core.safety.confirm import ConfirmRequest
    from timmy_core.safety.policy import Decision

    async def script(s, text, kw):
        d = Decision(Tier.WIDE, Action.ASK, "it downloads a file", "web.download", always_ask=True)
        ok = await s.broker.ask(ConfirmRequest(tool="browser_download", args={"url": "u"}, plain="Download u",
                                               decision=d), 5)
        d3 = Decision(Tier.DANGEROUS, Action.ASK, "it sends a message", "shell.send", require_click=True)
        ok3 = await s.broker.ask(ConfirmRequest(tool="run_shell", args={}, plain="Send", decision=d3), 5)
        return FakeReply(f"{ok} {ok3}", "x", "tool", None, False)

    srv, _ = await make_server(script)
    r, w = await asyncio.open_unix_connection(str(sock_path))

    async def send(o):
        w.write(json.dumps(o).encode() + b"\n")
        await w.drain()

    async def recv():
        return json.loads(await asyncio.wait_for(r.readline(), 3))
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "go"}})
    ask = await recv()
    while ask.get("event") != "confirm" or "confirm_id" not in ask["data"]:
        ask = await recv()
    assert ask["data"]["rememberable"] is True
    await send({"v": 1, "id": 2, "method": "confirm_reply",
                "params": {"confirm_id": ask["data"]["confirm_id"], "allow": True, "remember": True}})
    while True:
        m = await recv()
        if m.get("id") == 2:
            assert m["result"]["remembered"] is True
        if m.get("event") == "confirm" and "confirm_id" in m["data"]:
            ask3 = m
            break
    assert ask3["data"]["rememberable"] is False
    await send({"v": 1, "id": 3, "method": "confirm_reply",
                "params": {"confirm_id": ask3["data"]["confirm_id"], "allow": True, "remember": True}})
    while True:
        m = await recv()
        if m.get("id") == 3:
            assert m["ok"] is False and m["error"]["code"] == "bad_request"
            break
    assert srv.remembered.has("web.download") and not srv.remembered.has("shell.send")
    w.close()
