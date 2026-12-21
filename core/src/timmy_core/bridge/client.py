"""Async client for Timmy Bridge (app/Bridge), the Swift app that holds the macOS
permissions and serves privileged operations over a Unix socket.

Protocol (docs/phase2-contracts.md, "Bridge protocol"): newline-delimited JSON on
``~/.timmy/run/bridge.sock``. Request ``{"v":1,"id":N,"method":…,"params":{…}}``,
reply ``{"v":1,"id":N,"ok":true,"result":{…}}`` or ``{…,"ok":false,"error":{"code","message"}}``.

One connection carries many requests at once; replies are matched by id.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
BUNDLE_ID = "io.github.mrpythoneer.timmy"
DEFAULT_SOCKET = Path.home() / ".timmy" / "run" / "bridge.sock"
# core/src/timmy_core/bridge/client.py -> repo root is parents[4]
_REPO = Path(__file__).resolve().parents[4]
_CANDIDATES = (Path.home() / "Applications" / "Timmy.app",                 # installed by app/Bridge/install.sh
               _REPO / "app" / "Bridge" / "build" / "Timmy.app",
               _REPO / "app" / "Bridge" / "build" / "Timmy Bridge.app")      # before Phase 6


def _default_app() -> Path:
    if os.environ.get("TIMMY_BRIDGE_APP"):
        return Path(os.environ["TIMMY_BRIDGE_APP"])
    return next((c for c in _CANDIDATES if c.exists()), _CANDIDATES[0])


DEFAULT_APP = _default_app()

# Codes the bridge sends (fixed by the contract) ...
BRIDGE_CODES = frozenset({"permission_denied", "bad_ref", "user_active", "not_found", "bad_request", "internal"})
# ... and codes only this client raises.
CLIENT_CODES = frozenset({"unavailable", "timeout", "protocol"})


class BridgeError(Exception):
    """An error reply from the bridge, or a client-side failure.

    Bridge codes: permission_denied, bad_ref, user_active, not_found, bad_request, internal.
    Client codes: unavailable (cannot launch/connect, or the connection dropped),
    timeout (no reply in time), protocol (malformed reply).
    """

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class BridgeClient:
    def __init__(
        self,
        socket_path: str | os.PathLike[str] = DEFAULT_SOCKET,
        app_path: str | os.PathLike[str] = DEFAULT_APP,
        *,
        auto_launch: bool = True,
        launch_timeout: float = 5.0,
        call_timeout: float = 30.0,
    ):
        self.socket_path = Path(socket_path).expanduser()
        self.app_path = Path(app_path).expanduser()
        self.auto_launch = auto_launch
        self.launch_timeout = launch_timeout
        self.call_timeout = call_timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ids = itertools.count(1)
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def __aenter__(self) -> BridgeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def ensure_running(self) -> dict[str, Any]:
        """Connect, launching the app with ``open -g -a`` if needed; returns ``ping``.

        LaunchServices starts the app, so TCC attributes permissions to Timmy Bridge
        rather than to whatever process runs the core.
        """
        await self._ensure_connected(launch=True)
        return await self.ping()

    async def close(self) -> None:
        writer, task = self._writer, self._read_task
        self._writer = self._reader = None
        self._read_task = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._fail_pending(BridgeError("unavailable", "client closed"))

    async def _ensure_connected(self, *, launch: bool) -> None:
        async with self._connect_lock:
            if self.connected:
                return
            try:
                await self._open()
                return
            except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
                if not launch:
                    raise BridgeError("unavailable", f"bridge is not running ({e})") from e
            await self._launch()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.launch_timeout
            last: Exception | None = None
            while loop.time() < deadline:
                await asyncio.sleep(0.1)
                try:
                    await self._open()
                    return
                except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
                    last = e
            raise BridgeError(
                "unavailable",
                f"launched {self.app_path.name} but {self.socket_path} did not accept a connection "
                f"within {self.launch_timeout:g}s ({last}); see ~/.timmy/logs/bridge.log",
            )

    async def _launch(self) -> None:
        if not self.app_path.exists():
            raise BridgeError("unavailable", f"bridge app not found at {self.app_path}; run app/Bridge/build.sh && app/Bridge/install.sh")
        proc = await asyncio.create_subprocess_exec(
            "open", "-g", "-a", str(self.app_path),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise BridgeError("unavailable", f"open -g -a failed ({proc.returncode}): {err.decode(errors='replace').strip()}")

    async def _open(self) -> None:
        reader, writer = await asyncio.open_unix_connection(str(self.socket_path), limit=64 * 1024 * 1024)
        self._reader, self._writer = reader, writer
        self._read_task = asyncio.create_task(self._read_loop(reader), name="bridge-reader")

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        error = BridgeError("unavailable", "the bridge closed the connection")
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                fut = self._pending.pop(msg.get("id"), None) if isinstance(msg.get("id"), int) else None
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except (ConnectionError, OSError, ValueError) as e:  # ValueError: line over the limit
            error = BridgeError("unavailable", f"connection to the bridge failed: {e}")
        finally:
            if self._reader is reader:
                if self._writer is not None:
                    self._writer.close()
                self._reader = self._writer = None
                self._read_task = None
            self._fail_pending(error)

    def _fail_pending(self, error: BridgeError) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(error)

    # ------------------------------------------------------------------ generic call

    async def call(self, method: str, *, timeout: float | None = None, **params: Any) -> dict[str, Any]:
        """Send one request and return its ``result``; raise BridgeError on an error reply.

        ``None``-valued params are dropped, so optional arguments can be passed through.
        """
        if not self.connected:
            await self._ensure_connected(launch=self.auto_launch)
        assert self._writer is not None
        req_id = next(self._ids)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        body = {"v": PROTOCOL_VERSION, "id": req_id, "method": method,
                "params": {k: v for k, v in params.items() if v is not None}}
        try:
            async with self._write_lock:
                self._writer.write(json.dumps(body, separators=(",", ":")).encode() + b"\n")
                await self._writer.drain()
        except (ConnectionError, OSError, AttributeError) as e:
            self._pending.pop(req_id, None)
            raise BridgeError("unavailable", f"could not send to the bridge: {e}") from e
        try:
            reply = await asyncio.wait_for(fut, timeout if timeout is not None else self.call_timeout)
        except TimeoutError as e:
            self._pending.pop(req_id, None)
            raise BridgeError("timeout", f"{method} got no reply within {timeout or self.call_timeout:g}s") from e
        if reply.get("ok") is True:
            result = reply.get("result")
            if not isinstance(result, dict):
                raise BridgeError("protocol", f"{method}: reply has no result object")
            return result
        err = reply.get("error")
        if not isinstance(err, dict):
            raise BridgeError("protocol", f"{method}: error reply without an error object")
        raise BridgeError(str(err.get("code", "internal")), str(err.get("message", "")))

    # ------------------------------------------------------------------ typed wrappers

    async def ping(self) -> dict[str, Any]:
        """→ {version, protocol, pid, bundle_id, bundle_path, uptime_s, clients, methods}"""
        return await self.call("ping")

    async def permissions(self) -> dict[str, Any]:
        """Status only, never prompts.
        → {accessibility, screen_recording, input_monitoring, post_events: bool,
           microphone: "granted"|"denied"|"not_determined"|"restricted", automation_note}"""
        return await self.call("permissions")

    async def request_permission(self, kind: str, mode: str = "prompt") -> dict[str, Any]:
        """Prompt for (or with mode="settings", open the Settings pane of) a permission.
        kind: accessibility | screen_recording | input_monitoring | post_events | microphone | automation.
        Call only when the user asks. → {kind, granted, prompted, opened_settings}"""
        return await self.call("request_permission", kind=kind, mode=mode)

    async def ax_tree(self, pid: int | None = None, bundle_id: str | None = None, max_nodes: int = 300,
                      max_depth: int | None = None, include_menus: bool | None = None) -> dict[str, Any]:
        """Accessibility tree of the frontmost app (or pid / bundle_id).
        → {app, bundle_id, pid, lines: ['[n] AXRole "text" (x,y,w,h) actions:…'], refs: int, truncated}.
        Refs are valid until the next ax_tree for the same app."""
        return await self.call("ax_tree", pid=pid, bundle_id=bundle_id, max_nodes=max_nodes,
                               max_depth=max_depth, include_menus=include_menus)

    async def ax_act(self, ref: int, action: str, value: str | float | None = None,
                     pid: int | None = None) -> dict[str, Any]:
        """action: press | set_value | focus | show_menu | raise | confirm | cancel | increment |
        decrement, or a raw AX action name. pid defaults to the app of the last ax_tree."""
        return await self.call("ax_act", ref=ref, action=action, value=value, pid=pid)

    async def screenshot(self, target: str = "screen", pid: int | None = None,
                         window_id: int | None = None) -> dict[str, Any]:
        """target "screen" (main display) or "window" (front window of pid, default frontmost app).
        → {path, w, h (pixels), scale (px per point), origin [x,y] (screen points), target, …}"""
        return await self.call("screenshot", target=target, pid=pid, window_id=window_id)

    async def ocr(self, path: str | os.PathLike[str], region: list[float] | None = None,
                  languages: list[str] | None = None, min_conf: float | None = None) -> dict[str, Any]:
        """Vision text recognition. region = [x, y, w, h] in pixels.
        → {lines: [{text, box: [x, y, w, h] (pixels, top-left origin), conf}], w, h}"""
        return await self.call("ocr", path=str(path), region=region, languages=languages, min_conf=min_conf)

    async def input_click(self, x: float, y: float, button: str = "left", count: int = 1) -> dict[str, Any]:
        """Click at global screen points. Raises user_active if the user touched input < 1.5 s ago."""
        return await self.call("input_click", x=x, y=y, button=button, count=count)

    async def input_type(self, text: str) -> dict[str, Any]:
        """Type text (\\n presses Return, \\t presses Tab). The tool layer must screen secrets first."""
        return await self.call("input_type", text=text)

    async def input_key(self, keys: str) -> dict[str, Any]:
        """Key combo like "cmd+shift+4", or a space-separated sequence like "cmd+a delete"."""
        return await self.call("input_key", keys=keys)

    async def input_scroll(self, dx: int = 0, dy: int = 0, x: float | None = None, y: float | None = None,
                           units: str | None = None) -> dict[str, Any]:
        """dy > 0 scrolls down, dx > 0 scrolls right (lines; units="pixel" for pixels).
        x, y move the pointer there first."""
        return await self.call("input_scroll", dx=dx, dy=dy, x=x, y=y, units=units)

    async def user_idle_s(self) -> float:
        """Seconds since the last real keyboard/mouse event."""
        return float((await self.call("user_idle_s"))["seconds"])
