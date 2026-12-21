"""BridgeClient against a fake bridge (an asyncio Unix-socket server); no real app is launched."""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from timmy_core.bridge import BridgeClient, BridgeError
from timmy_core.bridge import client as client_mod


class FakeBridge:
    """Speaks the bridge wire format. `handler(method, params)` returns a result dict,
    raises BridgeError for an error reply, or returns the string "drop" to hang up."""

    def __init__(self, path: Path, handler=None):
        self.path = path
        self.handler = handler or (lambda m, p: {"method": m, "params": p})
        self.requests: list[dict] = []
        self.connections = 0
        self.server: asyncio.base_events.Server | None = None

    async def start(self):
        self.server = await asyncio.start_unix_server(self._serve, path=str(self.path))
        return self

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _serve(self, reader, writer):
        self.connections += 1
        try:
            while line := await reader.readline():
                req = json.loads(line)
                self.requests.append(req)
                asyncio.create_task(self._reply(req, writer))
        finally:
            writer.close()

    async def _reply(self, req, writer):
        try:
            out = self.handler(req["method"], req["params"])
            if asyncio.iscoroutine(out):
                out = await out
            if out == "drop":
                writer.close()
                return
            msg = {"v": 1, "id": req["id"], "ok": True, "result": out}
        except BridgeError as e:
            msg = {"v": 1, "id": req["id"], "ok": False, "error": {"code": e.code, "message": e.message}}
        writer.write(json.dumps(msg).encode() + b"\n")
        await writer.drain()


@pytest.fixture
def sock_path(tmp_path):
    # AF_UNIX paths are limited to 104 bytes on macOS; pytest's tmp_path can be longer.
    path = tmp_path / "b.sock"
    if len(str(path)) < 100:
        yield path
        return
    short = Path(tempfile.mkdtemp(prefix="tb", dir="/tmp"))
    try:
        yield short / "b.sock"
    finally:
        shutil.rmtree(short, ignore_errors=True)


@pytest.fixture
async def bridge(sock_path):
    fake = await FakeBridge(sock_path).start()
    yield fake
    await fake.stop()


def client(sock_path, **kw):
    kw.setdefault("app_path", "/nonexistent/Timmy Bridge.app")
    kw.setdefault("auto_launch", False)
    return BridgeClient(socket_path=sock_path, **kw)


async def test_call_roundtrip_uses_wire_format(bridge, sock_path):
    async with client(sock_path) as c:
        result = await c.call("ocr", path="/x.png", region=[1, 2, 3, 4], languages=None)
    assert result == {"method": "ocr", "params": {"path": "/x.png", "region": [1, 2, 3, 4]}}
    req = bridge.requests[0]
    assert req["v"] == 1 and isinstance(req["id"], int) and req["method"] == "ocr"
    assert "languages" not in req["params"]  # None params are dropped


async def test_error_reply_raises_bridge_error(bridge, sock_path):
    def handler(method, params):
        raise BridgeError("permission_denied", "Accessibility is not granted")

    bridge.handler = handler
    async with client(sock_path) as c:
        with pytest.raises(BridgeError) as info:
            await c.ax_tree()
    assert info.value.code == "permission_denied"
    assert "Accessibility" in info.value.message


async def test_concurrent_calls_matched_by_id(bridge, sock_path):
    async def handler(method, params):
        await asyncio.sleep(params["delay"])  # replies arrive out of order
        return {"n": params["n"]}

    bridge.handler = handler
    async with client(sock_path) as c:
        results = await asyncio.gather(*[c.call("echo", n=i, delay=(5 - i) * 0.01) for i in range(6)])
    assert [r["n"] for r in results] == list(range(6))
    assert bridge.connections == 1


async def test_typed_wrappers_send_contract_methods(bridge, sock_path):
    async with client(sock_path) as c:
        await c.ping()
        await c.permissions()
        await c.request_permission("accessibility")
        await c.ax_tree(bundle_id="com.apple.finder", max_nodes=50)
        await c.ax_act(12, "set_value", value="hello")
        await c.screenshot("window", pid=42)
        await c.ocr(Path("/tmp/s.png"), region=[0, 0, 10, 10])
        await c.input_click(100, 200, count=2)
        await c.input_type("hi\n")
        await c.input_key("cmd+shift+4")
        await c.input_scroll(dy=3)
    sent = [(r["method"], r["params"]) for r in bridge.requests]
    assert sent == [
        ("ping", {}),
        ("permissions", {}),
        ("request_permission", {"kind": "accessibility", "mode": "prompt"}),
        ("ax_tree", {"bundle_id": "com.apple.finder", "max_nodes": 50}),
        ("ax_act", {"ref": 12, "action": "set_value", "value": "hello"}),
        ("screenshot", {"target": "window", "pid": 42}),
        ("ocr", {"path": "/tmp/s.png", "region": [0, 0, 10, 10]}),
        ("input_click", {"x": 100, "y": 200, "button": "left", "count": 2}),
        ("input_type", {"text": "hi\n"}),
        ("input_key", {"keys": "cmd+shift+4"}),
        ("input_scroll", {"dx": 0, "dy": 3}),
    ]


async def test_user_idle_s_returns_float(bridge, sock_path):
    bridge.handler = lambda m, p: {"seconds": 12.5}
    async with client(sock_path) as c:
        assert await c.user_idle_s() == 12.5


async def test_user_active_is_a_plain_bridge_error(bridge, sock_path):
    def handler(method, params):
        raise BridgeError("user_active", "the user used the mouse or keyboard 0.4 s ago")

    bridge.handler = handler
    async with client(sock_path) as c:
        with pytest.raises(BridgeError) as info:
            await c.input_click(1, 1)
    assert info.value.code == "user_active"


async def test_dropped_connection_fails_pending_then_reconnects(bridge, sock_path):
    calls = {"n": 0}

    def handler(method, params):
        calls["n"] += 1
        return "drop" if calls["n"] == 1 else {"pong": True}

    bridge.handler = handler
    async with client(sock_path) as c:
        with pytest.raises(BridgeError) as info:
            await c.ping()
        assert info.value.code == "unavailable"
        assert await c.ping() == {"pong": True}
    assert bridge.connections == 2


async def test_call_timeout(bridge, sock_path):
    async def handler(method, params):
        await asyncio.sleep(1)
        return {}

    bridge.handler = handler
    async with client(sock_path) as c:
        with pytest.raises(BridgeError) as info:
            await c.call("slow", timeout=0.05)
    assert info.value.code == "timeout"


async def test_not_running_without_auto_launch(sock_path):
    async with client(sock_path) as c:
        with pytest.raises(BridgeError) as info:
            await c.ping()
    assert info.value.code == "unavailable"


async def test_ensure_running_launches_with_open_g_a(sock_path, tmp_path, monkeypatch):
    app = tmp_path / "Timmy Bridge.app"
    app.mkdir()
    launched: list[tuple] = []
    fake = FakeBridge(sock_path, handler=lambda m, p: {"pid": 1, "bundle_id": "io.github.mrpythoneer.timmy"})

    class Proc:
        returncode = 0

        async def communicate(self):
            await fake.start()  # the "app" comes up and binds the socket
            return b"", b""

    async def fake_exec(*args, **kwargs):
        launched.append(args)
        return Proc()

    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", fake_exec)
    try:
        async with BridgeClient(socket_path=sock_path, app_path=app) as c:
            info = await c.ensure_running()
            assert info["bundle_id"] == "io.github.mrpythoneer.timmy"
            await c.ensure_running()  # already connected: no second launch
    finally:
        await fake.stop()
    assert launched == [("open", "-g", "-a", str(app))]


async def test_ensure_running_times_out_when_socket_never_appears(sock_path, tmp_path, monkeypatch):
    app = tmp_path / "Timmy Bridge.app"
    app.mkdir()

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def fake_exec(*args, **kwargs):
        return Proc()

    monkeypatch.setattr(client_mod.asyncio, "create_subprocess_exec", fake_exec)
    async with BridgeClient(socket_path=sock_path, app_path=app, launch_timeout=0.3) as c:
        with pytest.raises(BridgeError) as info:
            await c.ensure_running()
    assert info.value.code == "unavailable"
    assert "did not accept" in info.value.message


async def test_missing_app_is_reported(sock_path):
    async with BridgeClient(socket_path=sock_path, app_path="/nonexistent/Timmy Bridge.app") as c:
        with pytest.raises(BridgeError) as info:
            await c.ensure_running()
    assert info.value.code == "unavailable"
    assert "build.sh" in info.value.message
