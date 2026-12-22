"""The phone server's line to Timmy's core: one connection, shared by every phone that's looking.

It never starts the core just because a phone is open, only when you ask something. That way a page left open in a pocket
doesn't keep models in memory.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..ipc.client import CoreClient
from ..ipc.server import IpcError

log = logging.getLogger("timmy.phone")
LOOK_EVERY_S, START_WAIT_S, KEEP = 2.0, 30.0, 30
ASK_FIELDS = ("confirm_id", "plain", "tier", "require_click", "source", "tool", "args", "reason")


class Link:
    def __init__(self, socket_path: str | os.PathLike[str], start_core: Callable[[], None] | None = None):
        self.path, self.start_core = socket_path, start_core
        self.client: CoreClient | None = None
        self.watchers: set[asyncio.Queue] = set()
        self.asks: dict[str, dict] = {}                 # open questions, newest last
        self.takeover: dict | None = None
        self.said: deque[dict] = deque(maxlen=KEEP)     # what this phone session showed; in memory only
        self.running: asyncio.Task | None = None
        self._connecting = asyncio.Lock()

    # ---- watching

    def watch(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self.watchers.add(q)
        return q

    def tell(self, kind: str, **data: Any) -> None:
        for q in list(self.watchers):
            try:
                q.put_nowait({"kind": kind, **data})
            except asyncio.QueueFull:                   # a phone that stopped reading starts over when it's back
                self.watchers.discard(q)

    def state(self) -> dict:
        now = time.monotonic()
        return {"awake": self.connected, "busy": self.running is not None, "said": list(self.said), "takeover": self.takeover,
                "asks": [{**a, "left_s": max(0, round(a["until"] - now))} for a in self.asks.values()]}

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.connected

    async def look(self) -> None:
        """While a phone is watching, joins a core that's already running. It gets the open questions with it."""
        while True:
            if self.watchers and not self.connected:
                with contextlib.suppress(IpcError, OSError):
                    await self._join()
            await asyncio.sleep(LOOK_EVERY_S)

    async def _join(self) -> CoreClient:
        async with self._connecting:
            if not self.connected:
                self.asks.clear()
                self.takeover = None
                client = CoreClient(self.path, on_event=self._event)
                try:
                    await client.connect()
                except BaseException:
                    await client.close()
                    raise
                self.client = client
                self.tell("awake", awake=True)
            return self.client

    async def _ready(self) -> CoreClient:
        try:
            return await self._join()
        except IpcError:
            if self.start_core is None:
                raise
        self.start_core()
        until = time.monotonic() + START_WAIT_S
        while True:
            await asyncio.sleep(0.25)
            try:
                return await self._join()
            except IpcError:
                if time.monotonic() > until:
                    raise

    # ---- doing

    def ask(self, text: str) -> bool:
        """Sends a request. False if one from a phone is still running."""
        if self.running is not None:
            return False
        self.said.append({"who": "you", "text": text})
        self.tell("you", text=text)
        self.running = asyncio.create_task(self._ask(text))
        return True

    async def _ask(self, text: str) -> None:
        ok, answer = False, "Something went wrong. Your Mac has the details."
        try:
            client = await self._ready()
            reply = await client.call("handle", timeout=None, text=text, via="phone")
            ok, answer = True, str(reply.get("text") or reply.get("summary") or "Done.")
        except IpcError as e:
            answer = {"stopped": "Stopped.", "busy": "Timmy is busy with something else. Try again in a moment.",
                      "unavailable": "Timmy didn't start. Your Mac has the details."}.get(e.code, answer)
            log.warning("a phone's request ended with %s", e.code)
        except Exception as e:                          # the phone always gets an ending
            log.warning("a phone's request broke: %s", type(e).__name__)
        finally:
            self.running = None
            self.said.append({"who": "timmy", "text": answer, "ok": ok})
            self.tell("answer", text=answer, ok=ok)

    async def stop(self) -> None:
        if self.connected:
            await self.client.call("stop")
        elif self.running:
            self.running.cancel()

    async def answer(self, confirm_id: str, allow: bool) -> bool:
        """Answers a question. False if it's already over."""
        if confirm_id not in self.asks or not self.connected:
            return False
        try:
            await self.client.call("confirm_reply", confirm_id=confirm_id, allow=allow)
        except IpcError:
            return False
        return True

    async def close(self) -> None:
        if self.client:
            await self.client.close()

    # ---- hearing

    def _event(self, message: dict) -> None:
        kind, data = message.get("event"), message.get("data") or {}
        mine = self.client is not None and message.get("origin") == self.client.conn
        if kind == "confirm" and "confirm_id" in data:
            ask = {k: data.get(k) for k in ASK_FIELDS}
            left = float(data.get("timeout_s") or 20)
            self.asks[data["confirm_id"]] = {**ask, "until": time.monotonic() + left}
            self.tell("ask", **ask, left_s=round(left))
        elif kind == "confirm_closed":
            self.asks.pop(data.get("confirm_id"), None)
            self.tell("ask_over", confirm_id=data.get("confirm_id"), allow=bool(data.get("allow")), by=data.get("by"))
        elif kind == "takeover_request":
            self.takeover = {"reason": data.get("reason")}
            self.tell("takeover", **self.takeover)
        elif kind == "takeover_closed":
            self.takeover = None
            self.tell("takeover_over")
        elif kind == "shutdown":
            self.asks.clear()
            self.takeover = None
            self.tell("awake", awake=False)
        elif mine and kind in ("answer_token", "chat_token"):
            self.tell("token", text=str(data.get("text", "")))
        elif mine and kind == "answer_reset":
            self.tell("reset")
        elif mine and kind == "tool_call":
            self.tell("step", tool=str(data.get("tool", "")))


def core_starter(core_folder: Path) -> Callable[[], None]:
    def start() -> None:
        path = f"/opt/homebrew/bin:{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        logs = Path("~/.timmy/logs").expanduser()
        logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(logs / "core.log", "ab") as out:
            subprocess.Popen(["uv", "run", "--project", str(core_folder), "timmy-core", "serve"], cwd=core_folder, stdin=subprocess.DEVNULL,
                             stdout=out, stderr=out, env={**os.environ, "PATH": path}, start_new_session=True)
    return start
