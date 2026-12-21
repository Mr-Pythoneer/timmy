"""End to end: IpcServer + FakeSession ↔ run_client / `timmy-core client` (a real subprocess)."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import time

import pytest

from ipc_fakes import confirm_request, make_server, sock_path  # noqa: F401  (fixtures)
from timmy_core.ipc import run_client
from timmy_core.ipc.client import deny_all, tty_confirm


def _asks(*specs):
    """A script that asks one confirmation per spec (dict of confirm_request kwargs + timeout)."""
    async def script(s, text, kw):
        for spec in specs:
            spec = dict(spec)
            timeout = spec.pop("timeout", 5.0)
            s.results.append(await s.broker.ask(confirm_request(**spec), timeout))
        return {"text": f"results={s.results}", "summary": "done", "route": "tool",
                "final": {"summary": "done", "verified": ["checked"], "not_verified": [], "needs_user": None,
                          "steps": 2, "stopped": None}, "spoken": False}
    return script


async def test_e2e_client_auto_answers_and_session_receives_true(make_server, sock_path):
    srv, session = await make_server(_asks({}))
    asked = []

    async def allow(data):
        asked.append(data)
        return True

    out, err = io.StringIO(), io.StringIO()
    code = await run_client("move it", socket_path=sock_path, confirm_fn=allow, out=out, err=err,
                            handle_sigint=False)
    assert code == 0
    assert session.results == [True]
    assert asked[0]["plain"] == "Move a.txt to b.txt"
    assert "results=[True]" in out.getvalue() and "Verified:" in out.getvalue()


async def test_e2e_deny_on_timeout_when_nobody_answers(make_server, sock_path):
    srv, session = await make_server(_asks({"timeout": 0.3}))

    async def never(data):
        await asyncio.sleep(3600)
        return True

    out, err = io.StringIO(), io.StringIO()
    t0 = time.monotonic()
    code = await run_client("move it", socket_path=sock_path, confirm_fn=never, out=out, err=err,
                            handle_sigint=False)
    assert code == 0 and session.results == [False]
    assert time.monotonic() - t0 < 2.0
    assert "closed: timeout, denied" in err.getvalue()


async def test_tty_confirm_without_a_terminal_denies_in_time(monkeypatch):
    from timmy_core.safety import confirm as confirm_mod
    monkeypatch.setattr(confirm_mod, "_tty_input", lambda prompt, t: None)    # no /dev/tty
    err = io.StringIO()
    ask = tty_confirm(err=err)
    assert await ask({"plain": "Delete everything", "tier": 3, "require_click": True, "timeout_s": 2}) is False
    assert "no answer in time: denied" in err.getvalue()


@pytest.mark.parametrize("data,answer,expected", [
    ({"tier": 2}, "y", True),
    ({"tier": 2}, "", False),
    ({"tier": 3, "require_click": True}, "y", False),        # Tier 3 needs the full word
    ({"tier": 3, "require_click": True}, "yes", True),
])
async def test_tty_confirm_answers(monkeypatch, data, answer, expected):
    from timmy_core.safety import confirm as confirm_mod
    monkeypatch.setattr(confirm_mod, "_tty_input", lambda prompt, t: answer)
    assert await tty_confirm(err=io.StringIO())({"plain": "x", "timeout_s": 5, **data}) is expected


@pytest.mark.parametrize("data,expected", [
    ({"tier": 2}, True),
    ({"tier": 2, "always_ask": True}, False),
    ({"tier": 3, "require_click": True}, False),
])
async def test_yes_tier2_never_covers_tier3_or_always_ask(monkeypatch, data, expected):
    from timmy_core.safety import confirm as confirm_mod
    monkeypatch.setattr(confirm_mod, "_tty_input", lambda prompt, t: None)
    assert await tty_confirm(yes_tier2=True, err=io.StringIO())({"plain": "x", "timeout_s": 2, **data}) is expected


async def test_json_mode_prints_every_message_as_a_line(make_server, sock_path):
    srv, session = await make_server(_asks({}))
    out = io.StringIO()
    code = await run_client("go", socket_path=sock_path, json_mode=True, confirm_fn=deny_all, out=out,
                            err=io.StringIO(), handle_sigint=False)
    assert code == 0 and session.results == [False]
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    kinds = [l.get("event") for l in lines[:-1]]
    assert kinds == ["confirm", "confirm_closed"]
    assert lines[-1]["ok"] is True and lines[-1]["result"]["text"] == "results=[False]"


async def test_client_only_answers_its_own_requests(make_server, sock_path):
    srv, session = await make_server(_asks({"timeout": 0.5}))
    bystander_asked = []

    async def bystander_confirm(data):
        bystander_asked.append(data)
        return True

    async def watch():
        # A second run_client whose own request is refused (busy), but which is connected while
        # the first request asks: it must not answer someone else's confirmation.
        return await run_client("me too", socket_path=sock_path, confirm_fn=bystander_confirm,
                                out=io.StringIO(), err=io.StringIO(), handle_sigint=False)

    async def owner_confirm(data):
        assert await watch() == 2            # busy
        return False

    code = await run_client("go", socket_path=sock_path, confirm_fn=owner_confirm, out=io.StringIO(),
                            err=io.StringIO(), handle_sigint=False)
    assert code == 0 and bystander_asked == [] and session.results == [False]


async def test_client_reports_unreachable_core(tmp_path):
    err = io.StringIO()
    code = await run_client("hi", socket_path=tmp_path / "none.sock", out=io.StringIO(), err=err,
                            handle_sigint=False)
    assert code == 2 and "not running" in err.getvalue()


# ---------------------------------------------------------------- the real CLI, as a subprocess

async def _cli(*args, timeout=20.0):
    """Run `timmy-core client …` with no controlling terminal (so /dev/tty can't answer)."""
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "timmy_core.cli", "client", *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True, env=env)
    out, err = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(), err.decode()


async def test_cli_json_yes_allows_tier2_and_denies_tier3_without_tty(make_server, sock_path):
    srv, session = await make_server(_asks({}, {"tier": 3, "require_click": True, "timeout": 3.0}))
    code, out, err = await _cli("--json", "--yes", "--socket", str(sock_path), "move then delete")
    assert code == 0, err
    assert session.results == [True, False]       # Tier 2 auto-allowed; Tier 3 had no terminal → denied
    lines = [json.loads(l) for l in out.splitlines()]
    assert [l["event"] for l in lines if "event" in l] == ["confirm", "confirm_closed", "confirm", "confirm_closed"]
    assert lines[-1]["ok"] is True
    assert "allowed (--yes)" in err and "no answer in time: denied" in err


async def test_cli_human_mode_and_status(make_server, sock_path):
    srv, session = await make_server()
    code, out, err = await _cli("--socket", str(sock_path), "hello there")
    assert code == 0, err
    assert "echo: hello there" in out
    assert "[route] chat" in err and "[call] fs_list" in err
    code, out, err = await _cli("--status", "--json", "--socket", str(sock_path))
    assert code == 0 and json.loads(out)["busy"] is False


async def test_cli_without_core_exits_2(tmp_path):
    code, out, err = await _cli("--socket", str(tmp_path / "none.sock"), "hi")
    assert code == 2 and "not running" in err


_SERVER_SCRIPT = """
import asyncio, sys
from timmy_core.ipc import IpcServer

class S:
    async def handle(self, text, *, modality="text", image=None):
        return {"text": "hi " + text}
    async def stop(self): pass
    async def shutdown(self):
        print("models unloaded", flush=True)

async def main():
    srv = IpcServer(lambda b, t, e: S(), socket_path=sys.argv[1], idle_exit_s=float(sys.argv[2]))
    print("ready", flush=True)
    print("exit:", await srv.run(), flush=True)

asyncio.run(main())
"""


async def _server_proc(sock, idle):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _SERVER_SCRIPT, str(sock), str(idle),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    for _ in range(100):
        if sock.exists():
            break
        await asyncio.sleep(0.05)
    return proc


@pytest.mark.parametrize("how", ["sigterm", "idle"])
async def test_server_process_exits_cleanly(sock_path, how):
    import signal
    proc = await _server_proc(sock_path, 0 if how == "sigterm" else 0.5)
    try:
        if how == "sigterm":
            code, out, err = await _cli("--socket", str(sock_path), "there")
            assert code == 0 and "hi there" in out, err
        else:   # in-process client: a CLI subprocess can take longer to start than the idle timer
            from timmy_core.ipc import CoreClient
            async with CoreClient(sock_path) as c:
                assert (await c.handle("there"))["text"] == "hi there"
        if how == "sigterm":
            proc.send_signal(signal.SIGTERM)
        out, err = await asyncio.wait_for(proc.communicate(), 10)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    assert proc.returncode == 0, err.decode()
    text = out.decode()
    assert "models unloaded" in text
    assert ("exit: signal SIGTERM" if how == "sigterm" else "exit: idle") in text
    assert not sock_path.exists()
