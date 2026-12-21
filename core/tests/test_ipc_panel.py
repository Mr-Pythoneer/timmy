"""Phase 7 contract §2: frames (subscribers only, throttled), browser_status, take_over + takeover_done,
audit_tail."""
from __future__ import annotations

import asyncio
import base64
import json

from ipc_fakes import make_server, sock_path  # noqa: F401
from timmy_core.safety.audit import AuditLog


class PanelSession:
    """Mixed into FakeSession by attribute assignment."""


async def _conn(path):
    r, w = await asyncio.open_unix_connection(str(path))
    ids = iter(range(1, 10_000))

    async def call(method, **params):
        rid = next(ids)
        w.write(json.dumps({"v": 1, "id": rid, "method": method, "params": params}).encode() + b"\n")
        await w.drain()
        while True:
            m = json.loads(await asyncio.wait_for(r.readline(), 3))
            if m.get("id") == rid:
                return m

    async def recv(t=1.0):
        return json.loads(await asyncio.wait_for(r.readline(), t))
    return call, recv, w


def _wire(session, tmp=None):
    state = {"sink": None, "taken": False}

    async def set_frame_sink(cb):
        state["sink"] = cb
        return True

    async def browser_status():
        return {"open": True, "headless": True, "url": "http://x/", "title": "X", "tabs": [], "takeover": state["taken"],
                "takeover_reason": ""}

    async def take_over(reason=""):
        state["taken"] = True
        return True

    async def hand_back():
        was, state["taken"] = state["taken"], False
        return was
    session.set_frame_sink, session.browser_status = set_frame_sink, browser_status
    session.take_over, session.hand_back = take_over, hand_back
    if tmp is not None:
        session.audit = AuditLog(tmp / "audit")
    return state


async def test_frames_go_only_to_subscribers_and_are_throttled(make_server, sock_path):
    srv, session = await make_server()
    state = _wire(session)
    a_call, a_recv, aw = await _conn(sock_path)
    b_call, b_recv, bw = await _conn(sock_path)
    r = await a_call("frames", on=True)
    assert r["result"] == {"on": True, "browser_open": True} and state["sink"] is not None
    for i in range(20):                         # a burst: at most 1 now + 1 pending per 0.2 s
        state["sink"](b"\xff\xd8jpeg%d" % i, {"w": 10, "h": 5, "url": "http://x/"})
    got = []
    try:
        while True:
            got.append(await a_recv(0.5))
    except asyncio.TimeoutError:
        pass
    frames = [m for m in got if m.get("event") == "browser_frame"]
    assert 1 <= len(frames) <= 3
    assert base64.b64decode(frames[-1]["data"]["jpeg"]).endswith(b"jpeg19")      # newest wins
    try:
        m = await b_recv(0.3)
        assert m.get("event") != "browser_frame"
    except asyncio.TimeoutError:
        pass
    await a_call("frames", on=False)
    assert state["sink"] is None
    aw.close(), bw.close()


async def test_disconnect_unsubscribes(make_server, sock_path):
    srv, session = await make_server()
    state = _wire(session)
    call, recv, w = await _conn(sock_path)
    await call("frames", on=True)
    w.close()
    for _ in range(20):
        await asyncio.sleep(0.05)
        if state["sink"] is None:
            break
    assert state["sink"] is None and not srv._frame_subs


async def test_take_over_and_hand_back(make_server, sock_path):
    srv, session = await make_server()
    state = _wire(session)
    call, recv, w = await _conn(sock_path)
    assert (await call("take_over", reason="me"))["result"] == {"taken": True}
    assert (await call("browser_status"))["result"]["takeover"] is True
    r = await call("takeover_done")
    assert r["ok"] and r["result"]["user_takeover"] is True and state["taken"] is False
    r = await call("takeover_done")
    assert r["ok"] is False and r["error"]["code"] == "not_found"
    w.close()


async def test_audit_tail(make_server, sock_path, tmp_path):
    srv, session = await make_server()
    _wire(session, tmp_path)
    for i in range(5):
        session.audit.write(kind="request" if i % 2 == 0 else "decision", summary=f"r{i}")
    call, recv, w = await _conn(sock_path)
    r = await call("audit_tail", n=3)
    ents = r["result"]["entries"]
    assert [e["summary"] for e in ents] == ["r2", "r3", "r4"] and "hash" not in ents[0]
    r = await call("audit_tail", n=10, kinds=["decision"])
    assert [e["summary"] for e in r["result"]["entries"]] == ["r1", "r3"]
    assert (await call("audit_tail", n=0))["error"]["code"] == "bad_request"
    w.close()
