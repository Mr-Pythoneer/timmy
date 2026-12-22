"""Shared fakes for the IPC tests: a FakeSession that follows the Phase 4 TimmySession interface."""
from __future__ import annotations

import asyncio
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

from timmy_core.ipc import IpcServer
from timmy_core.safety.confirm import ConfirmRequest
from timmy_core.safety.policy import Action, Decision, Tier


@dataclass
class FakeFinal:
    summary: str
    verified: list = field(default_factory=list)
    not_verified: list = field(default_factory=list)
    needs_user: str | None = None
    steps: int = 1
    stopped: str | None = None


@dataclass
class FakeReply:                     # mirrors the contract's Reply(text, summary, route, final, spoken)
    text: str
    summary: str
    route: str
    final: FakeFinal | None
    spoken: bool


def confirm_request(tier: int = 2, require_click: bool = False, always_ask: bool = False) -> ConfirmRequest:
    d = Decision(Tier(tier), Action.ASK, "it changes files", "fs.move", require_click=require_click,
                 always_ask=always_ask)
    return ConfirmRequest(tool="fs_move", args={"src": "~/a.txt", "dst": "~/b.txt"}, decision=d,
                          plain="Move a.txt to b.txt", source=None)


Script = Callable[["FakeSession", str, dict], Awaitable[Any]]


async def echo(session: FakeSession, text: str, kw: dict) -> FakeReply:
    session.on_event(_Ev("route", {"route": "chat", "source": "rules", "confidence": 0.9, "reason": "greeting"}))
    session.on_event(_Ev("tool_call", {"tool": "fs_list", "args": {"path": Path("/tmp")}, "cats": {"files"}}))
    return FakeReply(f"echo: {text}", "echoed", "chat", FakeFinal("echoed", verified=["said it"]),
                     kw.get("modality") == "voice")


@dataclass
class _Ev:
    kind: str
    data: dict


class FakeSession:
    def __init__(self, broker, takeover_broker, on_event, script: Script | None = None):
        self.broker, self.takeover_broker, self.on_event = broker, takeover_broker, on_event
        self.script = script or echo
        self.calls: list[tuple[str, dict]] = []
        self.results: list[Any] = []          # whatever the script stores (e.g. broker answers)
        self.stops = 0
        self.shutdowns = 0
        self.cancelled = asyncio.Event()

    async def handle(self, text: str, *, modality: str = "text", image: Path | None = None, via: str | None = None):
        kw = {"modality": modality, "image": image, **({"via": via} if via else {})}
        self.calls.append((text, kw))
        try:
            return await self.script(self, text, kw)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def stop(self) -> None:
        self.stops += 1

    async def shutdown(self) -> None:
        self.shutdowns += 1

    def status(self) -> dict:
        return {"models": {"loaded": []}, "router": {"enabled": False}}


def short_dir(tmp_path_factory) -> tuple[Path, Callable[[], None]]:
    """A directory short enough for an AF_UNIX path (104 bytes on macOS)."""
    d = tmp_path_factory.mktemp("s")
    if len(str(d / "run" / "core.sock")) < 100:
        return d, lambda: None
    d = Path(tempfile.mkdtemp(prefix="ti", dir="/tmp"))
    return d, lambda: shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def sock_path(tmp_path_factory):
    d, cleanup = short_dir(tmp_path_factory)
    yield d / "run" / "core.sock"
    cleanup()


@pytest.fixture
async def make_server(sock_path):
    servers: list[IpcServer] = []

    async def make(script: Script | None = None, *, start: bool = True, **kw) -> tuple[IpcServer, FakeSession]:
        kw.setdefault("idle_exit_s", None)
        from timmy_core.safety.remembered import Remembered
        kw.setdefault("remembered", Remembered(sock_path.parent / "always-allow.json"))
        srv = IpcServer(lambda b, t, e: FakeSession(b, t, e, script), socket_path=sock_path, **kw)
        if start:
            await srv.start()
        servers.append(srv)
        return srv, srv.session

    yield make
    for s in servers:
        await s.shutdown("test over")
