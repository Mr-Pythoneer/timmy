"""UI tools against a FakeBridge (no real bridge, no real input, no screenshots)."""
from __future__ import annotations

import pytest

from test_tools_common import FakeBridge, FakeBridgeError, make_ctx
from timmy_core.tools import get_tool, ui
from timmy_core.tools.base import Tier
from timmy_core.tools.ui import looks_secret, window_script

ui_tree, ui_act, shot, ocr = get_tool("ui_tree"), get_tool("ui_act"), get_tool("screenshot"), get_tool("ocr")
click, typ, key, scroll = (get_tool("input_click"), get_tool("input_type"), get_tool("input_key"),
                           get_tool("input_scroll"))
wm = get_tool("window_manage")

TREE = {"app": "TextEdit", "pid": 4242, "lines": ['[1] AXWindow "Untitled"', '[2] AXButton "Save"',
                                                    '[3] AXButton "Send"', '[4] AXSecureTextField "Password"'],
        "refs": 4}


# ---------------------------------------------------------------- secrets

@pytest.mark.parametrize("text", [
    "4111 1111 1111 1111", "4111-1111-1111-1111", "5555555555554444",   # Luhn-valid test cards
    "123456", "8472", "123 456",                                         # one-time codes / PINs
    "Tr0ub4dor&3x", "hunter2!Hunter2",                                    # password-shaped
    "sk-abcdefghijklmnopqrstuvwxyz123456", "ghp_abcdefghijklmnopqrstuvwxyz0123",
    "password: swordfish", "my PIN = 0000",
])
def test_looks_secret_catches(text):
    assert looks_secret(text), text


@pytest.mark.parametrize("text", [
    "hello world", "Meeting at 3pm on 2026-12-20", "Order #12345 shipped", "report_v2.txt",
    "https://example.com/a/b?c=1", "Call me at 555 0100", "The quick brown fox", "Example123",
    "1234 5678 9012 3456",                                                # 16 digits, fails Luhn
])
def test_looks_secret_allows_normal_text(text):
    assert looks_secret(text) is None, (text, looks_secret(text))


async def test_input_type_refuses_secrets_without_calling_bridge(tmp_path):
    bridge = FakeBridge()
    ctx = make_ctx(tmp_path, bridge=bridge)
    res = await typ.run({"text": "4111 1111 1111 1111"}, ctx)
    assert not res.ok and res.data["error"] == "secret" and "card" in res.output
    assert bridge.calls == []
    assert typ.tier_hint({"text": "4111 1111 1111 1111"}, ctx) == Tier.DANGEROUS
    res = await typ.run({"text": "hello there"}, ctx)
    assert res.ok and bridge.calls == [("input_type", {"text": "hello there"})]
    assert typ.tier_hint({"text": "hello"}, ctx) == Tier.WIDE


# ---------------------------------------------------------------- bridge missing / errors

async def test_no_bridge_gives_clear_error(tmp_path):
    ctx = make_ctx(tmp_path)
    for tool, args in ((ui_tree, {}), (ui_act, {"ref": "1"}), (shot, {}), (click, {"x": 1, "y": 1}),
                       (key, {"keys": "return"}), (scroll, {"dy": 1})):
        res = await tool.run(args, ctx)
        assert not res.ok and res.data["error"] == "no_bridge" and "Bridge" in res.output


async def test_permission_denied_names_the_permission(tmp_path):
    bridge = FakeBridge({"ax_tree": FakeBridgeError("permission_denied", "AX not trusted"),
                         "screenshot": FakeBridgeError("permission_denied", "screen_recording not granted"),
                         "input_click": {"ok": False, "error": {"code": "permission_denied", "message": "no"}}})
    ctx = make_ctx(tmp_path, bridge=bridge)
    res = await ui_tree.run({}, ctx)
    assert not res.ok and res.data["permission"] == "Accessibility" and "System Settings" in res.output
    res = await shot.run({}, ctx)
    assert not res.ok and res.data["permission"] == "Screen Recording"
    res = await click.run({"x": 5, "y": 6}, ctx)
    assert not res.ok and res.data["permission"] == "Accessibility"


async def test_user_active_and_bad_ref_and_unavailable(tmp_path):
    bridge = FakeBridge({"input_key": FakeBridgeError("user_active", "touched 0.4 s ago"),
                         "ax_act": FakeBridgeError("bad_ref", "ref 9 unknown"),
                         "input_scroll": FakeBridgeError("unavailable", "socket missing")})
    ctx = make_ctx(tmp_path, bridge=bridge)
    res = await key.run({"keys": "cmd+s"}, ctx)
    assert not res.ok and res.data["error"] == "user_active"
    res = await ui_act.run({"ref": "9"}, ctx)
    assert not res.ok and "ui_tree again" in res.output
    res = await scroll.run({"dy": 3}, ctx)
    assert not res.ok and res.data["error"] == "no_bridge"


# ---------------------------------------------------------------- tree / act

async def test_ui_tree_is_untrusted_and_remembers_refs(tmp_path):
    bridge = FakeBridge({"ax_tree": TREE})
    ctx = make_ctx(tmp_path, bridge=bridge)
    res = await ui_tree.run({"max_nodes": 50}, ctx)
    assert res.ok and res.untrusted and res.source == "TextEdit"
    assert '[2] AXButton "Save"' in res.output and "pid 4242" in res.output
    assert bridge.calls == [("ax_tree", {"max_nodes": 50})]
    # tiers depend on what the ref is
    assert ui_act.tier_hint({"ref": "2"}, ctx) == Tier.CONTAINED
    assert ui_act.tier_hint({"ref": "[3]"}, ctx) == Tier.DANGEROUS                       # "Send"
    assert ui_act.tier_hint({"ref": "4", "action": "set_value", "value": "x"}, ctx) == Tier.DANGEROUS
    assert ui_act.tier_hint({"ref": "2", "app": "Mail"}, ctx) == Tier.WIDE
    assert ui_tree.tier_hint({"app": "Messages"}, ctx) == Tier.WIDE
    assert ui_tree.tier_hint({}, ctx) == Tier.READ


async def test_ui_tree_by_app_and_bundle(tmp_path, monkeypatch):
    bridge = FakeBridge({"ax_tree": TREE})
    ctx = make_ctx(tmp_path, bridge=bridge)
    monkeypatch.setattr(ui, "find_app_pid", lambda name: 777 if name == "TextEdit" else None)
    await ui_tree.run({"app": "TextEdit"}, ctx)
    assert bridge.calls[-1] == ("ax_tree", {"max_nodes": 300, "pid": 777})
    await ui_tree.run({"app": "com.apple.TextEdit"}, ctx)
    assert bridge.calls[-1] == ("ax_tree", {"max_nodes": 300, "bundle_id": "com.apple.TextEdit"})
    res = await ui_tree.run({"app": "NotRunningApp"}, ctx)
    assert not res.ok and "open_app" in res.output


async def test_ui_act_sends_int_ref_and_refuses_secret_values(tmp_path):
    bridge = FakeBridge({"ax_tree": TREE, "ax_act": {"message": "pressed"}})
    ctx = make_ctx(tmp_path, bridge=bridge)
    await ui_tree.run({}, ctx)
    res = await ui_act.run({"ref": "[2]", "action": "press"}, ctx)
    assert res.ok and bridge.calls[-1] == ("ax_act", {"ref": 2, "action": "press"})
    assert "Save" in res.output
    res = await ui_act.run({"ref": "1", "action": "set_value", "value": "Tr0ub4dor&3x"}, ctx)
    assert not res.ok and res.data["error"] == "secret"
    res = await ui_act.run({"ref": "1", "action": "set_value"}, ctx)
    assert not res.ok
    res = await ui_act.run({"ref": "1", "action": "set_value", "value": "Dear Bob"}, ctx)
    assert res.ok and bridge.calls[-1] == ("ax_act", {"ref": 1, "action": "set_value", "value": "Dear Bob"})


# ---------------------------------------------------------------- screenshot / ocr / input

async def test_screenshot_and_ocr(tmp_path, monkeypatch):
    img = tmp_path / "ws" / "shot.png"
    bridge = FakeBridge({"screenshot": {"path": str(img), "w": 100, "h": 50},
                         "ocr": {"lines": [{"text": "Hello", "box": [1, 2, 30, 10], "conf": 0.9}]}})
    ctx = make_ctx(tmp_path, bridge=bridge)
    monkeypatch.setattr(ui, "find_app_pid", lambda name: 99)
    res = await shot.run({"target": "window", "app": "Safari"}, ctx)
    assert res.ok and str(img) in res.output and bridge.calls[-1] == ("screenshot", {"target": "window", "pid": 99})
    res = await ocr.run({"path": "shot.png"}, ctx)
    assert not res.ok and res.data["error"] == "not_found"
    img.write_bytes(b"\x89PNG")
    res = await ocr.run({"path": "shot.png", "region": [0, 0, 10, 10]}, ctx)
    assert res.ok and res.untrusted and "Hello  @(1, 2, 30, 10)" in res.output
    assert bridge.calls[-1] == ("ocr", {"path": str(img.resolve()), "region": [0, 0, 10, 10]})
    res = await ocr.run({"path": "shot.png", "region": [1, 2]}, ctx)
    assert not res.ok


async def test_ocr_refuses_blocked_path(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "x.png").write_bytes(b"\x89PNG")
    bridge = FakeBridge()
    ctx = make_ctx(tmp_path, bridge=bridge, blocklist=[str(vault)])
    res = await ocr.run({"path": str(vault / "x.png")}, ctx)
    assert not res.ok and res.data["error"] == "blocked" and bridge.calls == []


async def test_input_tools_forward_args(tmp_path):
    bridge = FakeBridge()
    ctx = make_ctx(tmp_path, bridge=bridge)
    assert (await click.run({"x": "10", "y": 20, "count": 2}, ctx)).ok
    assert bridge.calls[-1] == ("input_click", {"x": 10.0, "y": 20, "button": "left", "count": 2})
    assert (await key.run({"keys": "cmd+s"}, ctx)).ok
    assert bridge.calls[-1] == ("input_key", {"keys": "cmd+s"})
    assert (await scroll.run({"dy": -3}, ctx)).ok
    assert bridge.calls[-1] == ("input_scroll", {"dx": 0, "dy": -3})
    for t in (click, key, scroll):
        assert t.tier_hint({}, ctx) == Tier.WIDE


async def test_sync_bridge_and_generic_call_also_work(tmp_path):
    class SyncBridge:
        def __init__(self):
            self.calls = []

        def call(self, method, **params):
            self.calls.append((method, params))
            return {"ok": True}

    b = SyncBridge()
    res = await key.run({"keys": "escape"}, make_ctx(tmp_path, bridge=b))
    assert res.ok and b.calls == [("input_key", {"keys": "escape"})]


# ---------------------------------------------------------------- window_manage (scripts only, never run)

def test_window_scripts():
    assert 'tell application "Notes" to activate' == window_script("focus", {"app": "Notes"})
    s = window_script("move", {"app": 'We"ird', "x": 10, "y": 20})
    assert 'process "We\\"ird"' in s and "set position of window 1 to {10, 20}" in s
    assert "set size of window 1 to {800, 600}" in window_script("resize", {"app": "Notes", "w": 800, "h": 600})
    assert 'pn is "Notes"' in window_script("list", {"app": "Notes"})
    assert "if true then" in window_script("list", {})


async def test_window_manage_tiers_and_validation(tmp_path):
    ctx = make_ctx(tmp_path)
    assert wm.tier_hint({"action": "list"}, ctx) == Tier.READ
    assert wm.tier_hint({"action": "move", "app": "Notes", "x": 0, "y": 0}, ctx) == Tier.CONTAINED
    res = await wm.run({"action": "move", "app": "Notes"}, ctx)
    assert not res.ok and "x, y" in res.output
    res = await wm.run({"action": "focus", "app": "Notes"}, make_ctx(tmp_path, dry_run=True))
    assert res.ok and res.data["dry_run"]
