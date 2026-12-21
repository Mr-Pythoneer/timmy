"""The bridge guard: no screenshots, accessibility reads or input while a protected app is in front."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from timmy_core.tools import ui
from timmy_core.safety.sensitive_apps import why_sensitive


class FakeBridge:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(**kw):
            self.calls.append(name)
            return {"ok": True, "path": "/tmp/x.png"}
        return f


def test_bridge_refuses_when_protected_app_is_in_front(monkeypatch):
    import timmy_core.tools.system as system
    b = FakeBridge()
    ctx = SimpleNamespace(bridge=b)
    monkeypatch.setattr(system, "front_app", lambda: "Bitwarden")
    for m in ("screenshot", "ax_tree", "input_key", "input_type"):
        res, err = asyncio.run(ui.bridge_call(ctx, m, keys="cmd+c"))
        assert res is None and err.data["rule"] == "app.sensitive"
    assert b.calls == []
    monkeypatch.setattr(system, "front_app", lambda: "Notes")
    res, err = asyncio.run(ui.bridge_call(ctx, "screenshot", target="screen"))
    assert err is None and b.calls == ["screenshot"]


def test_named_target_is_checked_and_ocr_of_a_file_is_not_guarded(monkeypatch):
    import timmy_core.tools.system as system
    monkeypatch.setattr(system, "front_app", lambda: "Notes")
    b = FakeBridge()
    ctx = SimpleNamespace(bridge=b)
    res, err = asyncio.run(ui.bridge_call(ctx, "ax_tree", bundle_id="com.bitwarden.desktop"))
    assert err is not None and b.calls == []
    res, err = asyncio.run(ui.bridge_call(ctx, "ocr", path="/tmp/x.png"))
    assert err is None and b.calls == ["ocr"]


def test_names():
    assert why_sensitive("Exam.net.app") and why_sensitive("keychain access") and not why_sensitive("Notes")
