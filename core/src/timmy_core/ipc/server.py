"""The core's front door: a Unix-socket server the Swift app (and `timmy-core client`) talk to.

Protocol v1 (full spec: docs/ipc.md). Newline-delimited UTF-8 JSON on
``~/.timmy/run/core.sock`` (dir 0700, socket 0600, same-uid peers only).

    request  {"v":1,"id":7,"method":"handle","params":{"text":"…","modality":"text"}}
    reply    {"v":1,"id":7,"ok":true,"result":{…}}
             {"v":1,"id":7,"ok":false,"error":{"code":"busy","message":"…"}}
    event    {"v":1,"event":"tool_call","data":{…},"req":7,"origin":3}

One ``handle`` runs at a time; ``ping``/``status``/``stop``/``confirm_reply``/
``takeover_done`` are always answered, even mid-request, because every request
runs in its own task. Session events fan out to every connected client, tagged
with the id of the ``handle`` request that caused them (``req``) and the
connection that sent it (``origin``).

The server exits by itself after ``idle_exit_s`` (default 600) with no client
connected and nothing running, and shuts the session down on the way out (the
session's manager unloads the models).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import ctypes.util
import dataclasses
import enum
import itertools
import json
import logging
import os
import signal
import socket
import stat
import struct
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("timmy.ipc")

PROTOCOL_VERSION = 1
SUPPORTED_VERSIONS = (1,)
DEFAULT_SOCKET = Path.home() / ".timmy" / "run" / "core.sock"
DEFAULT_IDLE_EXIT_S = 600.0
MAX_LINE = 16 * 1024 * 1024            # one message, bytes
FRAME_FPS = 5.0                        # browser_frame events per second, at most (Phase 7)
FRAME_MAX_BEHIND = 3                   # a panel this many messages behind skips frames
MAX_QUEUED = 10_000                    # outbound messages a slow client may fall behind by
SUN_PATH_MAX = 104                     # sizeof(sockaddr_un.sun_path) on macOS, including the NUL
STOP_GRACE_S = 1.0                     # how long `stop` waits for the running request to unwind

# Error codes the server sends (docs/ipc.md, "Errors").
ERROR_CODES = frozenset({
    "bad_request", "unknown_method", "unsupported_version", "busy", "stopped",
    "not_found", "shutting_down", "internal",
})

# Methods answered in their own task, never queued behind a running `handle`.
METHODS = ("ping", "status", "warm", "handle", "stop", "stop_speech", "confirm_reply", "takeover_done", "shutdown",
           "frames", "browser_status", "take_over", "audit_tail", "forget")


class IpcError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------- encoding

def jsonable(o: Any) -> Any:
    """Best-effort conversion of session objects (dataclasses, Paths, sets, enums) to JSON."""
    if o is None or isinstance(o, (bool, int, float, str)):
        return o
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    if isinstance(o, (set, frozenset)):
        try:
            return sorted(jsonable(v) for v in o)
        except TypeError:
            return [jsonable(v) for v in o]
    if isinstance(o, enum.Enum):
        return jsonable(o.value)
    if isinstance(o, os.PathLike):
        return os.fspath(o)
    if isinstance(o, bytes):
        return o.decode("utf-8", "replace")
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {f.name: jsonable(getattr(o, f.name)) for f in dataclasses.fields(o)}
    for attr in ("to_dict", "as_dict"):
        fn = getattr(o, attr, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                return jsonable(fn())
    if hasattr(o, "__dict__"):
        return {k: jsonable(v) for k, v in vars(o).items() if not k.startswith("_")}
    return repr(o)


def encode(msg: dict) -> bytes:
    return json.dumps(jsonable(msg), ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


# ---------------------------------------------------------------- peer credentials

_libc: Any = None


def _getpeereid(fd: int) -> int:
    """getpeereid(2) through ctypes, as app/Bridge's SocketServer does in Swift."""
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        _libc.getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
        _libc.getpeereid.restype = ctypes.c_int
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    if _libc.getpeereid(fd, ctypes.byref(uid), ctypes.byref(gid)) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"getpeereid: {os.strerror(err)}")
    return int(uid.value)


SOL_LOCAL = 0                                         # <sys/un.h>
LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 0x001)
_XUCRED = struct.Struct("IIh16I")                     # cr_version, cr_uid, cr_ngroups, cr_groups[NGROUPS]


def _local_peercred(sock: socket.socket) -> int:
    """getsockopt(SOL_LOCAL, LOCAL_PEERCRED) → struct xucred; the kernel call getpeereid wraps."""
    raw = sock.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, _XUCRED.size)
    version, uid, *_ = _XUCRED.unpack(raw[:_XUCRED.size].ljust(_XUCRED.size, b"\0"))
    if version != 0:                                   # XUCRED_VERSION
        raise OSError(f"LOCAL_PEERCRED: unexpected xucred version {version}")
    return int(uid)


def peer_uid(sock: socket.socket) -> int:
    """The uid of the process on the other end of a connected AF_UNIX socket."""
    if sys.platform == "darwin" or "bsd" in sys.platform:
        try:
            return _getpeereid(sock.fileno())
        except (OSError, AttributeError):
            return _local_peercred(sock)
    so_peercred = getattr(socket, "SO_PEERCRED", None)   # Linux, for CI only
    if so_peercred is None:
        raise OSError("no way to read peer credentials on this platform")
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i")))
    return int(uid)


# ---------------------------------------------------------------- socket file

def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _can_connect(path: Path) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(0.5)
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def remove_stale_socket(path: Path) -> bool:
    """Remove a socket left behind by a crashed core. Refuses to touch a live one or a non-socket.

    Returns True when something was removed.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(st.st_mode):
        raise IpcError("internal", f"{path} exists and is not a socket; refusing to replace it")
    if _can_connect(path):
        raise IpcError("internal", f"another Timmy core is already serving {path}")
    os.unlink(path)
    log.info("removed stale socket %s", path)
    return True


# ---------------------------------------------------------------- bookkeeping

@dataclasses.dataclass
class _Conn:
    serial: int
    writer: asyncio.StreamWriter
    queue: asyncio.Queue
    connected_at: float
    send_task: asyncio.Task | None = None
    tasks: set = dataclasses.field(default_factory=set)
    closed: bool = False
    trusted: bool | None = None         # is it Timmy.app itself? asked once, when it matters


@dataclasses.dataclass
class _Running:
    req: Any                    # the client's id for the handle request
    origin: int                 # connection serial that sent it
    text: str
    started: float
    task: asyncio.Task


@dataclasses.dataclass
class _Speech:
    req: Any
    origin: int | None
    task: asyncio.Task
    speaker: Any = None


@dataclasses.dataclass
class Pending:
    """A question waiting for a client: a confirmation or a takeover."""
    kind: str                   # "confirm" | "takeover"
    pid: str
    future: asyncio.Future
    event: str                  # event kind to replay to late joiners
    data: dict
    req: Any
    origin: int | None
    deadline: float


SessionFactory = Callable[[Any, Any, Callable[[Any], None]], Any]


class IpcServer:
    """asyncio Unix-socket server in front of one ``TimmySession``.

    ``session_factory(broker, takeover_broker, on_event)`` builds the session; the server
    hands it an ``IpcBroker`` and ``IpcTakeoverBroker`` (``ipc/brokers.py``) that ask over
    the socket, and an ``on_event`` that fans events out to every client.
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        socket_path: str | os.PathLike[str] = DEFAULT_SOCKET,
        idle_exit_s: float | None = DEFAULT_IDLE_EXIT_S,
        confirm_timeout_s: float = 20.0,
        takeover_timeout_s: float = 600.0,
        stop_grace_s: float = STOP_GRACE_S,
        status_extra: Callable[[], dict] | None = None,
        uid_fn: Callable[[socket.socket], int] = peer_uid,
        speaker_factory: Callable[[], Any] | None = None,
        approver: Callable[[socket.socket], bool] | None = None,
        remembered: Any = None,
    ):
        from .brokers import IpcBroker, IpcTakeoverBroker
        self.socket_path = Path(socket_path).expanduser()
        self.idle_exit_s = idle_exit_s if idle_exit_s and idle_exit_s > 0 else None
        self.confirm_timeout_s = float(confirm_timeout_s)
        self.takeover_timeout_s = float(takeover_timeout_s)
        self.stop_grace_s = float(stop_grace_s)
        self.status_extra = status_extra
        self.uid_fn = uid_fn
        self.broker = IpcBroker(self, timeout_s=self.confirm_timeout_s)
        self.takeover_broker = IpcTakeoverBroker(self, timeout_s=self.takeover_timeout_s)
        self.session = session_factory(self.broker, self.takeover_broker, self.on_event)
        self.started_at = time.monotonic()
        self.last_activity = self.started_at
        self.exit_reason: str | None = None
        self.approver = approver               # who may say yes to Tier 3 (None: any client; tests, no app installed)
        self.rejected = 0                      # peers refused by the uid check
        self._conns: dict[int, _Conn] = {}
        self._serials = itertools.count(1)
        self._running: _Running | None = None
        self._warming: asyncio.Task | None = None
        self.pending: dict[str, Pending] = {}
        self._server: asyncio.base_events.Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._done: asyncio.Event | None = None
        self._idle_task: asyncio.Task | None = None
        self._shutting_down = False
        self._shutdown_task: asyncio.Task | None = None
        self._sock_id: tuple[int, int] | None = None
        # Phase 6 (docs/phase6-contracts.md §3): spoken replies. speaker_factory() -> a voice.tts.Speaker;
        # None means this server never speaks (tests, --no-speech).
        self.speaker_factory = speaker_factory
        # Phase 7: the panel's live view. Frames go only to subscribed connections, ≤ FRAME_FPS, newest wins.
        self._frame_subs: set[int] = set()
        self._frame_seq = 0
        self._frame_last = 0.0
        self._frame_pending: tuple[bytes, dict] | None = None
        self._frame_timer: asyncio.TimerHandle | None = None
        if remembered is None:
            from ..safety.remembered import Remembered
            remembered = Remembered()
        self.remembered = remembered            # "always allow" answers (safety/remembered.py)
        self._speech: _Speech | None = None

    # ------------------------------------------------------------ lifecycle

    @property
    def busy(self) -> bool:
        return self._running is not None

    @property
    def clients(self) -> int:
        return len(self._conns)

    async def start(self) -> None:
        if len(os.fsencode(self.socket_path)) >= SUN_PATH_MAX:
            raise IpcError("internal", f"socket path is too long for AF_UNIX ({SUN_PATH_MAX - 1} bytes max): "
                                       f"{self.socket_path}")
        self._loop = asyncio.get_running_loop()
        self._done = asyncio.Event()
        ensure_private_dir(self.socket_path.parent)
        remove_stale_socket(self.socket_path)
        # cleanup_socket=False: Python would remove the file as soon as we stop accepting. We remove it last, so while it
        # exists the app knows this core is still unloading its models.
        self._server = await asyncio.start_unix_server(self._accept, path=str(self.socket_path), limit=MAX_LINE,
                                                       cleanup_socket=False)
        st = os.lstat(self.socket_path)
        self._sock_id = (st.st_dev, st.st_ino)
        os.chmod(self.socket_path, 0o600)       # the 0700 dir already keeps others out of the window
        self.last_activity = time.monotonic()
        if self.idle_exit_s:
            self._idle_task = asyncio.create_task(self._idle_watch(), name="ipc-idle")
        log.info("listening on %s (idle exit %s)", self.socket_path,
                 f"{self.idle_exit_s:g} s" if self.idle_exit_s else "off")

    async def wait_closed(self) -> str | None:
        assert self._done is not None
        await self._done.wait()
        if self._shutdown_task is not None:
            await asyncio.shield(self._shutdown_task)
        return self.exit_reason

    async def run(self, *, handle_signals: bool = True) -> str | None:
        """start → wait for idle exit / `shutdown` / SIGTERM / SIGINT → clean shutdown."""
        await self.start()
        loop = asyncio.get_running_loop()
        installed = []
        if handle_signals:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.add_signal_handler(sig, self.request_shutdown, f"signal {sig.name}")
                    installed.append(sig)
        try:
            return await self.wait_closed()
        finally:
            for sig in installed:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
            await self.shutdown("exit")

    def request_shutdown(self, reason: str) -> None:
        if self._shutdown_task is None and self._loop is not None:
            self._shutdown_task = self._loop.create_task(self.shutdown(reason), name="ipc-shutdown")

    async def shutdown(self, reason: str = "shutdown") -> None:
        """Stop accepting, cancel the running request, close clients, unload models, remove the socket."""
        if self._shutting_down:
            if self._shutdown_task is not None and asyncio.current_task() is not self._shutdown_task:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._shutdown_task)
            return
        self._shutting_down = True
        self.exit_reason = self.exit_reason or reason
        log.info("shutting down (%s)", reason)
        if self._idle_task is not None and self._idle_task is not asyncio.current_task():
            self._idle_task.cancel()
        if self._server is not None:
            self._server.close()
        with contextlib.suppress(Exception):
            await self._stop_running(reason="shutdown")
        if self._warming is not None and not self._warming.done():      # no model may load after "closed"
            self._warming.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._warming
        with contextlib.suppress(Exception):
            await self._stop_speech()
        self._broadcast({"v": PROTOCOL_VERSION, "event": "shutdown", "data": {"reason": reason}, "req": None,
                         "origin": None})
        for conn in list(self._conns.values()):
            await self._close_conn(conn, flush=True)
        await self._close_session()
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2.0)
        with contextlib.suppress(FileNotFoundError):
            st = os.lstat(self.socket_path)
            # only ours: a new core may already listen at this path
            if stat.S_ISSOCK(st.st_mode) and (st.st_dev, st.st_ino) == self._sock_id:
                os.unlink(self.socket_path)
        if self._done is not None:
            self._done.set()

    async def _close_session(self) -> None:
        """Let the session unload its models. Tries shutdown(), then aclose(), then close()."""
        for name in ("shutdown", "aclose", "close"):
            fn = getattr(self.session, name, None)
            if callable(fn):
                try:
                    r = fn()
                    if asyncio.iscoroutine(r) or isinstance(r, Awaitable):
                        await asyncio.wait_for(r, 30.0)
                except Exception as e:
                    log.warning("session.%s() failed: %r", name, e)
                return
        log.warning("session has no shutdown/aclose/close; models may stay loaded until their idle timer")

    async def _idle_watch(self) -> None:
        assert self.idle_exit_s
        tick = max(0.05, min(5.0, self.idle_exit_s / 4))
        while not self._shutting_down:
            await asyncio.sleep(tick)
            if self._conns or self._running is not None or self.pending or self._speech is not None:
                self.last_activity = time.monotonic()
                continue
            if time.monotonic() - self.last_activity >= self.idle_exit_s:
                log.info("no client and nothing running for %.0f s: exiting", self.idle_exit_s)
                self.request_shutdown("idle")
                return

    # ------------------------------------------------------------ connections

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        try:
            uid = self.uid_fn(sock)
        except Exception as e:
            uid = None
            log.warning("could not read peer credentials: %r", e)
        if uid != os.getuid():
            self.rejected += 1
            log.warning("rejected client with uid %s (we are %s)", uid, os.getuid())
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        if self._shutting_down:
            writer.close()
            return
        conn = _Conn(next(self._serials), writer, asyncio.Queue(), time.monotonic())
        self._conns[conn.serial] = conn
        self.last_activity = time.monotonic()
        conn.send_task = asyncio.create_task(self._sender(conn), name=f"ipc-send-{conn.serial}")
        # A client that connects mid-question still gets to answer it.
        for p in list(self.pending.values()):
            self._send(conn, self._event_msg(p.event, p.data | {"timeout_s": max(0.0, round(p.deadline - time.monotonic(), 1))},
                                             p.req, p.origin))
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:                       # line over MAX_LINE
                    self._send(conn, _error(None, "bad_request", f"message over {MAX_LINE} bytes"))
                    break
                except (ConnectionError, OSError):
                    break
                if not line:
                    break
                if not line.strip():
                    continue
                self._dispatch(conn, line)
        finally:
            await self._close_conn(conn, flush=True)

    async def _close_conn(self, conn: _Conn, *, flush: bool) -> None:
        if conn.serial in self._frame_subs:
            self._frame_subs.discard(conn.serial)
            if not self._frame_subs:
                await self._frames_off()
        if conn.closed:
            return
        conn.closed = True
        self._conns.pop(conn.serial, None)
        self.last_activity = time.monotonic()
        if flush and conn.send_task is not None:
            conn.queue.put_nowait(None)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(conn.send_task), 1.0)
        if conn.send_task is not None:
            conn.send_task.cancel()
        # In-flight requests finish on their own (their replies are dropped). A running
        # `handle` outlives its client on purpose: `stop`, shutdown, or its own end finishes it.
        conn.writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(conn.writer.wait_closed(), 1.0)

    async def _sender(self, conn: _Conn) -> None:
        try:
            while True:
                msg = await conn.queue.get()
                if msg is None:
                    return
                conn.writer.write(msg)
                await conn.writer.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            return

    def _send(self, conn: _Conn, msg: dict | bytes) -> None:
        if conn.closed:
            return
        if conn.queue.qsize() >= MAX_QUEUED:
            log.warning("client %d is %d messages behind: dropping it", conn.serial, MAX_QUEUED)
            conn.closed = True
            self._conns.pop(conn.serial, None)
            conn.writer.close()
            return
        try:
            data = msg if isinstance(msg, bytes) else encode(msg)
        except Exception as e:  # pragma: no cover - jsonable() falls back to repr
            data = encode(_error(msg.get("id") if isinstance(msg, dict) else None, "internal", f"unencodable: {e!r}"))
        conn.queue.put_nowait(data)

    def _broadcast(self, msg: dict) -> None:
        data = encode(msg)
        for conn in list(self._conns.values()):
            self._send(conn, data)

    # ------------------------------------------------------------ events

    def _event_msg(self, kind: str, data: Any, req: Any, origin: int | None) -> dict:
        return {"v": PROTOCOL_VERSION, "event": kind, "data": data if isinstance(data, dict) else {"value": data},
                "req": req, "origin": origin}

    def emit(self, kind: str, data: Any = None) -> None:
        """Fan an event out to every client, tagged with the running request. Thread-safe."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not loop:
                loop.call_soon_threadsafe(self.emit, kind, data)
                return
        r = self._running
        self._broadcast(self._event_msg(str(kind), jsonable(data if data is not None else {}),
                                        r.req if r else None, r.origin if r else None))

    def on_event(self, ev: Any) -> None:
        """The session's ``on_event``: takes an AgentEvent-like (``.kind``/``.data``), a dict, or a (kind, data) pair."""
        try:
            if isinstance(ev, dict):
                kind, data = ev.get("kind") or ev.get("event") or "event", ev.get("data", {k: v for k, v in ev.items() if k != "kind"})
            elif isinstance(ev, tuple) and len(ev) == 2:
                kind, data = ev
            else:
                kind, data = getattr(ev, "kind", type(ev).__name__), getattr(ev, "data", ev)
            self.emit(kind, data)
        except Exception as e:  # a bad event must never break the session
            log.warning("could not forward event %r: %r", ev, e)

    # ------------------------------------------------------------ questions (used by brokers.py)

    def open_question(self, kind: str, event: str, data: dict, timeout_s: float) -> Pending:
        assert self._loop is not None, "server not started"
        pid = uuid.uuid4().hex[:12]
        r = self._running
        p = Pending(kind, pid, self._loop.create_future(), event, {f"{kind}_id": pid, **data, "timeout_s": timeout_s},
                    r.req if r else None, r.origin if r else None, time.monotonic() + timeout_s)
        self.pending[pid] = p
        self._broadcast(self._event_msg(event, p.data, p.req, p.origin))
        return p

    def close_question(self, p: Pending, **outcome: Any) -> None:
        if self.pending.pop(p.pid, None) is None:
            return
        self._broadcast(self._event_msg(f"{p.kind}_closed", {f"{p.kind}_id": p.pid, **outcome}, p.req, p.origin))

    def _answer(self, kind: str, pid: str | None, value: Any) -> bool:
        if pid is None:
            matches = [p for p in self.pending.values() if p.kind == kind]
            if len(matches) != 1:
                return False
            p = matches[0]
        else:
            p = self.pending.get(pid)
            if p is None or p.kind != kind:
                return False
        if p.future.done():
            return False
        p.future.set_result(value)
        return True

    # ------------------------------------------------------------ requests

    def _dispatch(self, conn: _Conn, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self._send(conn, _error(None, "bad_request", f"not JSON: {e}"))
            return
        if not isinstance(msg, dict):
            self._send(conn, _error(None, "bad_request", "a request is a JSON object"))
            return
        rid = msg.get("id")
        if rid is not None and (not isinstance(rid, (int, str)) or isinstance(rid, bool)):
            self._send(conn, _error(None, "bad_request", "id must be an integer or a string"))
            return
        v = msg.get("v", PROTOCOL_VERSION)
        if v not in SUPPORTED_VERSIONS:
            self._send(conn, _error(rid, "unsupported_version",
                                    f"protocol version {v!r} is not supported; this core speaks {list(SUPPORTED_VERSIONS)}"))
            return
        method, params = msg.get("method"), msg.get("params", {})
        if not isinstance(method, str):
            self._send(conn, _error(rid, "bad_request", "method missing"))
            return
        if params is None:
            params = {}
        if not isinstance(params, dict):
            self._send(conn, _error(rid, "bad_request", "params must be an object"))
            return
        if method not in METHODS:
            self._send(conn, _error(rid, "unknown_method", f"unknown method {method!r}; known: {', '.join(METHODS)}"))
            return
        self.last_activity = time.monotonic()
        if method == "handle":
            # Claim the slot synchronously so two handles can never both start.
            try:
                self._begin_handle(conn, rid, params)
            except IpcError as e:
                self._send(conn, _error(rid, e.code, e.message))
            return
        t = asyncio.create_task(self._call(conn, rid, method, params), name=f"ipc-{method}-{conn.serial}")
        conn.tasks.add(t)
        t.add_done_callback(conn.tasks.discard)

    async def _call(self, conn: _Conn, rid: Any, method: str, params: dict) -> None:
        try:
            result = await getattr(self, f"_m_{method}")(conn, params)
            self._send(conn, {"v": PROTOCOL_VERSION, "id": rid, "ok": True, "result": result})
        except IpcError as e:
            self._send(conn, _error(rid, e.code, e.message))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("%s failed", method)
            self._send(conn, _error(rid, "internal", f"{type(e).__name__}: {e}"))

    # --- handle

    def _begin_handle(self, conn: _Conn, rid: Any, params: dict) -> None:
        if self._shutting_down:
            raise IpcError("shutting_down", "the core is shutting down")
        if self._running is not None:
            r = self._running
            raise IpcError("busy", f"already handling request {r.req!r} from client {r.origin} "
                                   f"({time.monotonic() - r.started:.0f} s); send stop first or wait")
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise IpcError("bad_request", "params.text must be a non-empty string")
        modality = params.get("modality", "text")
        if modality not in ("text", "voice"):
            raise IpcError("bad_request", "params.modality must be \"text\" or \"voice\"")
        kwargs: dict[str, Any] = {"modality": modality}
        image = params.get("image")
        if image is not None:
            if not isinstance(image, str) or not image:
                raise IpcError("bad_request", "params.image must be a file path string")
            p = Path(image).expanduser()
            if not p.is_absolute():
                raise IpcError("bad_request", "params.image must be an absolute path")
            if not p.is_file():
                raise IpcError("bad_request", f"params.image does not exist: {p}")
            kwargs["image"] = p
        muted = params.get("muted", False)
        if not isinstance(muted, bool):
            raise IpcError("bad_request", "params.muted must be a boolean")
        via = params.get("via")
        if via is not None:
            if via not in ("phone", "robot"):
                raise IpcError("bad_request", "params.via must be \"phone\" or \"robot\"")
            kwargs["via"] = via
        unknown = set(params) - {"text", "modality", "image", "muted", "via"}
        if unknown:
            raise IpcError("bad_request", f"unknown params for handle: {sorted(unknown)}")
        self._halt_speech_now()                      # a new request silences the last answer
        task = asyncio.create_task(self._run_handle(conn, rid, text, kwargs, speak=(modality == "voice" and not muted)),
                                   name=f"ipc-handle-{conn.serial}")
        self._running = _Running(rid, conn.serial, text, time.monotonic(), task)
        conn.tasks.add(task)
        task.add_done_callback(conn.tasks.discard)

    async def _run_handle(self, conn: _Conn, rid: Any, text: str, kwargs: dict, speak: bool = False) -> None:
        await asyncio.sleep(0)            # let _begin_handle record self._running first
        msg: dict
        to_say: str | None = None
        try:
            reply = await self.session.handle(text, **kwargs)
            result = jsonable(reply)
            msg = {"v": PROTOCOL_VERSION, "id": rid, "ok": True, "result": result}
            if speak and isinstance(result, dict) and result.get("spoken"):
                to_say = str(result.get("summary") or result.get("text") or "").strip() or None
        except asyncio.CancelledError:
            msg = _error(rid, "stopped", "stopped before it finished")
        except Exception as e:
            log.exception("handle failed")
            msg = _error(rid, "internal", f"{type(e).__name__}: {e}")
        finally:
            if self._running is not None and self._running.task is asyncio.current_task():
                self._running = None
            self.last_activity = time.monotonic()
        self._send(conn, msg)
        if to_say and self.speaker_factory is not None and not self._shutting_down:
            self._start_speech(to_say, rid, conn.serial)

    # --- speech (contract §3): the reply first, then speech_start … speech_end

    def _start_speech(self, text: str, req: Any, origin: int | None) -> None:
        from ..voice.speakable import spoken_text  # noqa: PLC0415
        say = spoken_text(text)
        if not say:
            return
        last = self._speech.task if self._speech is not None else None
        self._halt_speech_now()
        task = asyncio.create_task(self._speak(say, req, origin, last), name="ipc-speech")
        self._speech = _Speech(req, origin, task)
        task.add_done_callback(lambda t, s=self._speech: self._speech_done(s))

    def _speech_done(self, sp: "_Speech") -> None:
        if self._speech is sp:
            self._speech = None
            self.last_activity = time.monotonic()

    async def _speak(self, say: str, req: Any, origin: int | None, last: asyncio.Task | None = None) -> None:
        sp = self._speech
        end: dict[str, Any] = {"req": req, "stopped": False, "stop_latency_s": None, "first_audio_s": None}
        started = False
        speaker = None

        def progress(kind: str, data: dict) -> None:
            if kind == "sentence":
                self._broadcast(self._event_msg("speech_sentence", {**data, "req": req}, req, origin))

        try:
            speaker = await asyncio.to_thread(self.speaker_factory)   # the first call loads the voice (~1.7 s)
            if last is not None:      # one shared speaker: starting before the old answer has stopped would un-stop it
                await asyncio.wait({last}, timeout=2)
            if sp is not None:
                sp.speaker = speaker
            speaker.on_event = progress
            self._broadcast(self._event_msg("speech_start", {"text": say, "req": req}, req, origin))
            started = True
            rep = await speaker.speak(say)
            end.update(stopped=bool(getattr(rep, "stopped", False)),
                       stop_latency_s=getattr(rep, "stop_latency_s", None),
                       first_audio_s=getattr(rep, "first_audio_s", None))
        except asyncio.CancelledError:
            end["stopped"] = True
        except Exception as e:
            log.warning("speech failed: %r", e)
            end["error"] = f"{type(e).__name__}: {e}"
        finally:
            if getattr(speaker, "on_event", None) is progress:   # the next answer may already have taken over
                speaker.on_event = None
            if started or "error" in end:
                self._broadcast(self._event_msg("speech_end", jsonable(end), req, origin))

    def _halt_speech_now(self) -> bool:
        """Barge-in without waiting: silence the current speech (or cancel it before it starts)."""
        sp = self._speech
        if sp is None:
            return False
        speaker = sp.speaker
        if speaker is not None and getattr(speaker, "speaking", False):
            speaker.stop()
        else:
            sp.task.cancel()
        return True

    async def _stop_speech(self) -> bool:
        sp = self._speech
        if not self._halt_speech_now() or sp is None:
            return False
        with contextlib.suppress(Exception):
            await asyncio.wait({sp.task}, timeout=1.0)
        return True

    async def _m_stop_speech(self, conn: _Conn, params: dict) -> dict:
        return {"stopped": await self._stop_speech()}

    # --- stop

    async def _stop_running(self, *, reason: str) -> bool:
        r = self._running
        if r is None:
            return False
        log.info("stopping request %r (%s)", r.req, reason)
        stop = getattr(self.session, "stop", None)
        stopper = None
        if callable(stop):
            async def _call_stop():
                res = stop()
                if asyncio.iscoroutine(res) or isinstance(res, Awaitable):
                    await res
            stopper = asyncio.create_task(_call_stop(), name="ipc-session-stop")
        r.task.cancel()
        for p in list(self.pending.values()):       # outstanding questions are denied
            if not p.future.done():
                p.future.set_result(None)
        done, _ = await asyncio.wait({r.task}, timeout=self.stop_grace_s)
        if not done:
            log.warning("request %r did not unwind within %.1f s", r.req, self.stop_grace_s)
        if stopper is not None:
            try:
                await asyncio.wait_for(stopper, max(1.0, self.stop_grace_s))
            except Exception as e:
                log.warning("session.stop() failed or hung: %r", e)
        return True

    async def _m_stop(self, conn: _Conn, params: dict) -> dict:
        was = self._running
        speech = await self._stop_speech()
        stopped = await self._stop_running(reason=f"stop from client {conn.serial}")
        return {"stopped": stopped, "req": was.req if was else None, "origin": was.origin if was else None,
                "speech_stopped": speech}

    # --- small methods

    async def _m_ping(self, conn: _Conn, params: dict) -> dict:
        from .. import __version__ as core_version  # noqa: PLC0415
        return {"pong": True, "protocol": PROTOCOL_VERSION, "version": core_version, "pid": os.getpid(),
                "conn": conn.serial, "uptime_s": round(time.monotonic() - self.started_at, 1),
                "clients": self.clients, "busy": self.busy}

    async def _m_warm(self, conn: _Conn, params: dict) -> dict:
        """The user opened Timmy or started talking: load the tool model meanwhile, if memory is free. Answers at once."""
        warm = getattr(self.session, "warm", None)
        if self._running is None and callable(warm) and (self._warming is None or self._warming.done()):
            self._warming = asyncio.create_task(warm())
        return {"warming": self._warming is not None and not self._warming.done()}

    async def _m_forget(self, conn: _Conn, params: dict) -> dict:
        """The user cleared the conversation: the session drops its memory of it, on disk too."""
        if self.busy:
            raise IpcError("busy", "a request is running")
        fn = getattr(self.session, "forget", None)
        if callable(fn):
            fn()
        return {"forgotten": callable(fn)}

    async def _m_status(self, conn: _Conn, params: dict) -> dict:
        r = self._running
        out: dict[str, Any] = {
            "busy": r is not None,
            "speaking": self._speech is not None,
            "request": ({"req": r.req, "origin": r.origin, "text": r.text[:200],
                         "running_s": round(time.monotonic() - r.started, 1)} if r else None),
            "pending": [{"kind": p.kind, "id": p.pid, "event": p.event, "req": p.req,
                         "expires_in_s": round(max(0.0, p.deadline - time.monotonic()), 1)}
                        for p in self.pending.values()],
            "clients": self.clients,
            "conn": conn.serial,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self.started_at, 1),
            "idle_exit_s": self.idle_exit_s,
            "memory": _memory(),
        }
        session_status = getattr(self.session, "status", None)
        if callable(session_status):
            try:
                s = session_status()
                if asyncio.iscoroutine(s) or isinstance(s, Awaitable):
                    s = await asyncio.wait_for(s, 5.0)
                out["session"] = jsonable(s)
            except Exception as e:
                out["session"] = {"error": repr(e)}
        else:
            mgr = getattr(self.session, "manager", None)
            if mgr is not None and callable(getattr(mgr, "status", None)):
                with contextlib.suppress(Exception):
                    out["models"] = jsonable(mgr.status())
            cfg = getattr(self.session, "cfg", None)
            if cfg is not None:
                with contextlib.suppress(Exception):
                    out["router"] = {"enabled": bool(cfg.data.get("router", {}).get("enabled", False))}
        if self.status_extra is not None:
            with contextlib.suppress(Exception):
                out.update(jsonable(self.status_extra()))
        return out

    async def _need_the_app(self, conn: _Conn, what: str) -> None:
        """Only Timmy.app itself, where a person clicked, may do this (ipc/approver.py)."""
        if self.approver is None:
            return
        if conn.trusted is None:
            conn.trusted = await asyncio.to_thread(self.approver, conn.writer.get_extra_info("socket"))
        if not conn.trusted:
            log.warning("refused: a program that isn't Timmy.app tried to %s", what)
            raise IpcError("forbidden", f"only a click in Timmy's own window can {what}")

    async def _m_confirm_reply(self, conn: _Conn, params: dict) -> dict:
        cid, allow = params.get("confirm_id"), params.get("allow")
        remember = params.get("remember", False)
        if not isinstance(cid, str) or not isinstance(allow, bool) or not isinstance(remember, bool):
            raise IpcError("bad_request", "confirm_reply needs {confirm_id: string, allow: bool, remember?: bool}")
        p = self.pending.get(cid)
        data = dict(p.data) if p is not None and p.kind == "confirm" else {}
        if remember and allow and not data.get("rememberable"):
            raise IpcError("bad_request", "this question can't be remembered (Tier 3, or it follows untrusted content)")
        if allow and data.get("require_click"):
            await self._need_the_app(conn, "say yes to this")
        if not self._answer("confirm", cid, allow):
            raise IpcError("not_found", f"no open confirmation {cid!r} (already answered, timed out, or stopped)")
        remembered = False
        if remember and allow:
            remembered = self.remembered.add(str(data.get("rule") or ""), tier=int(data.get("tier", 3)),
                                             require_click=bool(data.get("require_click")),
                                             after_untrusted=bool(data.get("source")),
                                             example=str(data.get("plain") or ""))
        return {"accepted": True, "confirm_id": cid, "allow": allow, "remembered": remembered}

    # --- the panel (Phase 7 contract §2)

    def _on_frame(self, jpeg: bytes, meta: dict) -> None:
        """BrowserSession's screencast callback (on the loop). Throttled to FRAME_FPS, newest frame wins."""
        if not self._frame_subs:
            return
        self._frame_pending = (jpeg, meta)
        wait = self._frame_last + 1.0 / FRAME_FPS - time.monotonic()
        if wait <= 0:
            self._flush_frame()
        elif self._frame_timer is None and self._loop is not None:
            self._frame_timer = self._loop.call_later(wait, self._flush_frame)

    def _flush_frame(self) -> None:
        self._frame_timer = None
        pending, self._frame_pending = self._frame_pending, None
        if pending is None or not self._frame_subs:
            return
        jpeg, meta = pending
        self._frame_seq += 1
        self._frame_last = time.monotonic()
        data = encode(self._event_msg("browser_frame", {
            "jpeg": base64.b64encode(jpeg).decode("ascii"), "w": meta.get("w"), "h": meta.get("h"),
            "url": meta.get("url"), "seq": self._frame_seq}, None, None))
        for serial in list(self._frame_subs):
            conn = self._conns.get(serial)
            if conn is None:
                self._frame_subs.discard(serial)
            elif conn.queue.qsize() <= FRAME_MAX_BEHIND:     # a slow panel skips frames, it isn't dropped
                self._send(conn, data)

    async def _frames_off(self) -> None:
        if self._frame_timer is not None:
            self._frame_timer.cancel()
            self._frame_timer = None
        self._frame_pending = None
        fn = getattr(self.session, "set_frame_sink", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                await fn(None)

    async def _m_frames(self, conn: _Conn, params: dict) -> dict:
        on = params.get("on")
        if not isinstance(on, bool):
            raise IpcError("bad_request", "frames needs {on: bool}")
        fn = getattr(self.session, "set_frame_sink", None)
        if on:
            self._frame_subs.add(conn.serial)
            open_ = bool(await fn(self._on_frame)) if callable(fn) else False
        else:
            self._frame_subs.discard(conn.serial)
            if not self._frame_subs:
                await self._frames_off()
            b = getattr(self.session, "browser", None)
            open_ = bool(callable(b) and b() is not None and getattr(b(), "is_open", False))
        return {"on": on, "browser_open": open_}

    async def _m_browser_status(self, conn: _Conn, params: dict) -> dict:
        fn = getattr(self.session, "browser_status", None)
        if not callable(fn):
            return {"open": False, "headless": None, "url": "", "title": "", "tabs": [], "takeover": False,
                    "takeover_reason": ""}
        return jsonable(await fn())

    async def _m_take_over(self, conn: _Conn, params: dict) -> dict:
        reason = params.get("reason", "")
        if not isinstance(reason, str):
            raise IpcError("bad_request", "take_over reason must be a string")
        fn = getattr(self.session, "take_over", None)
        return {"taken": bool(await fn(reason[:200])) if callable(fn) else False}

    async def _m_audit_tail(self, conn: _Conn, params: dict) -> dict:
        n, kinds = params.get("n", 200), params.get("kinds")
        if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 500:
            raise IpcError("bad_request", "audit_tail n must be an integer 1..500")
        if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)):
            raise IpcError("bad_request", "audit_tail kinds must be a list of strings")
        audit = getattr(self.session, "audit", None)
        tail = getattr(audit, "tail", None)
        if not callable(tail):
            return {"entries": []}
        entries = await asyncio.to_thread(tail, n, set(kinds) if kinds else None)
        return {"entries": jsonable(entries)}

    async def _m_takeover_done(self, conn: _Conn, params: dict) -> dict:
        tid, cancel = params.get("takeover_id"), params.get("cancel", False)
        if (tid is not None and not isinstance(tid, str)) or not isinstance(cancel, bool):
            raise IpcError("bad_request", "takeover_done takes {takeover_id?: string, cancel?: bool}")
        if not cancel:
            await self._need_the_app(conn, "hand the browser back")
        if not self._answer("takeover", tid, not cancel):
            # a takeover the user started from the panel has no open question: end it here
            fn = getattr(self.session, "hand_back", None)
            if tid is None and callable(fn) and await fn():
                return {"accepted": True, "takeover_id": None, "cancel": cancel, "user_takeover": True}
            raise IpcError("not_found", "no open takeover" + (f" {tid!r}" if tid else ""))
        return {"accepted": True, "takeover_id": tid, "cancel": cancel}

    async def _m_shutdown(self, conn: _Conn, params: dict) -> dict:
        self.request_shutdown(f"shutdown from client {conn.serial}")
        return {"shutting_down": True}


def _error(rid: Any, code: str, message: str) -> dict:
    return {"v": PROTOCOL_VERSION, "id": rid, "ok": False, "error": {"code": code, "message": message}}


def _memory() -> dict:
    out: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        import psutil
        out["core_rss_gb"] = round(psutil.Process().memory_info().rss / 2**30, 2)
        out["macos_available_gb"] = round(psutil.virtual_memory().available / 2**30, 2)
    return out


__all__ = ["IpcServer", "IpcError", "PROTOCOL_VERSION", "DEFAULT_SOCKET", "DEFAULT_IDLE_EXIT_S", "ERROR_CODES",
           "METHODS", "peer_uid", "remove_stale_socket", "ensure_private_dir", "jsonable", "encode"]
