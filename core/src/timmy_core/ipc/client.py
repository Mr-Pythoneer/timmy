"""Client side of the core socket (docs/ipc.md): ``CoreClient`` plus ``timmy-core client``.

``CoreClient`` is what a Python script (or a test) uses; the Swift app speaks the
same wire format. ``run_client`` is the terminal test client: it sends one
``handle``, prints the events, and answers confirmations and takeovers for its
own request from ``/dev/tty`` (never stdin). No answer in time means no.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, TextIO

from .server import DEFAULT_SOCKET, MAX_LINE, PROTOCOL_VERSION, IpcError, jsonable

EventFn = Callable[[dict], "Awaitable[None] | None"]
ConfirmFn = Callable[[dict], Awaitable[bool]]          # confirm event data -> allow?
TakeoverFn = Callable[[dict], Awaitable[bool]]         # takeover_request data -> handed back?


class CoreClient:
    """One connection to the core. Replies are matched by id; events go to ``on_event``.

    Client-side error codes (besides the server's): ``unavailable`` (cannot connect, or the
    connection dropped), ``timeout``, ``protocol``.
    """

    def __init__(self, socket_path: str | os.PathLike[str] = DEFAULT_SOCKET, *,
                 on_event: EventFn | None = None, call_timeout: float = 10.0):
        self.socket_path = Path(socket_path).expanduser()
        self.on_event = on_event
        self.call_timeout = call_timeout
        self.conn: int | None = None          # our connection serial, learned from ping
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._write_lock = asyncio.Lock()
        self._event_tasks: set[asyncio.Task] = set()
        self.closed = asyncio.Event()

    @property
    def connected(self) -> bool:
        # When the core goes away, reading ends first. The writer alone would still look fine.
        return self._writer is not None and not self._writer.is_closing() and not self.closed.is_set()

    async def connect(self) -> dict:
        """Connect and ``ping``; returns the ping result (its ``conn`` tags our own requests' events)."""
        try:
            self._reader, self._writer = await asyncio.open_unix_connection(str(self.socket_path), limit=MAX_LINE)
        except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
            raise IpcError("unavailable", f"Timmy core is not running on {self.socket_path} ({e}); "
                                          "start it with `timmy-core serve`") from e
        self.closed.clear()
        self._read_task = asyncio.create_task(self._read_loop(self._reader), name="core-client-reader")
        pong = await self.call("ping")
        self.conn = pong.get("conn")
        return pong

    async def __aenter__(self) -> CoreClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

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
        for t in list(self._event_tasks):
            t.cancel()
        self._fail_pending(IpcError("unavailable", "client closed"))
        self.closed.set()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        error = IpcError("unavailable", "the core closed the connection")
        try:
            while line := await reader.readline():
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "event" in msg:
                    self._deliver(msg)
                    continue
                fut = self._pending.pop(msg.get("id"), None) if isinstance(msg.get("id"), int) else None
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except (ConnectionError, OSError, ValueError) as e:
            error = IpcError("unavailable", f"connection to the core failed: {e}")
        finally:
            self._fail_pending(error)
            self.closed.set()

    def _deliver(self, msg: dict) -> None:
        if self.on_event is None:
            return
        try:
            r = self.on_event(msg)
        except Exception:
            return
        if asyncio.iscoroutine(r):
            t = asyncio.create_task(r)
            self._event_tasks.add(t)
            t.add_done_callback(self._event_tasks.discard)

    def _fail_pending(self, error: IpcError) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(error)

    async def call(self, method: str, *, timeout: float | None | str = "default", **params: Any) -> dict:
        """Send one request, return its ``result``; raise IpcError on an error reply.

        ``timeout=None`` waits forever (``handle`` does); the default is ``call_timeout``.
        """
        if not self.connected:
            raise IpcError("unavailable", "not connected")
        assert self._writer is not None
        rid = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        body = {"v": PROTOCOL_VERSION, "id": rid, "method": method,
                "params": {k: jsonable(v) for k, v in params.items() if v is not None}}
        try:
            async with self._write_lock:
                self._writer.write(json.dumps(body, separators=(",", ":")).encode() + b"\n")
                await self._writer.drain()
        except (ConnectionError, OSError) as e:
            self._pending.pop(rid, None)
            raise IpcError("unavailable", f"could not send to the core: {e}") from e
        t = self.call_timeout if timeout == "default" else timeout
        try:
            reply = await asyncio.wait_for(fut, t)  # type: ignore[arg-type]
        except TimeoutError as e:
            self._pending.pop(rid, None)
            raise IpcError("timeout", f"{method} got no reply within {t:g} s") from e
        if reply.get("ok") is True:
            result = reply.get("result")
            return result if isinstance(result, dict) else {"value": result}
        err = reply.get("error")
        if not isinstance(err, dict):
            raise IpcError("protocol", f"{method}: error reply without an error object")
        raise IpcError(str(err.get("code", "internal")), str(err.get("message", "")))

    # typed wrappers
    async def ping(self) -> dict:
        return await self.call("ping")

    async def status(self) -> dict:
        return await self.call("status")

    async def stop(self) -> dict:
        return await self.call("stop")

    async def handle(self, text: str, *, modality: str = "text", image: str | os.PathLike | None = None) -> dict:
        return await self.call("handle", timeout=None, text=text, modality=modality,
                               image=os.fspath(image) if image is not None else None)

    async def confirm_reply(self, confirm_id: str, allow: bool, remember: bool = False) -> dict:
        kw = {"remember": True} if remember and allow else {}
        return await self.call("confirm_reply", confirm_id=confirm_id, allow=allow, **kw)

    async def takeover_done(self, *, cancel: bool = False, takeover_id: str | None = None) -> dict:
        return await self.call("takeover_done", cancel=cancel, takeover_id=takeover_id)

    async def shutdown(self) -> dict:
        return await self.call("shutdown")


# ---------------------------------------------------------------- terminal answers

def _tty_line(prompt: str, timeout_s: float) -> Awaitable[str | None]:
    """Read one line from /dev/tty in a daemon thread (so exiting never waits on it)."""
    from ..safety.confirm import _tty_input
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def work() -> None:
        try:
            ans = _tty_input(prompt, timeout_s)
        except Exception:
            ans = None
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(ans))

    threading.Thread(target=work, name="tty-answer", daemon=True).start()
    return fut


def render_confirm(data: dict) -> str:
    tier = data.get("tier", 2)
    lines = ["", f"── Timmy wants to act (tier {tier}{', needs a deliberate yes' if data.get('require_click') else ''}) ──",
             f"  {data.get('plain', '')}"]
    args = "  ".join(f"{k}={v}" for k, v in (data.get("args") or {}).items())
    if data.get("tool"):
        lines.append(f"  tool: {data['tool']}   {args}"[:400])
    if data.get("reason"):
        lines.append(f"  why it asks: {data['reason']}  [{data.get('rule', '')}]")
    if data.get("always_ask"):
        lines.append("  (Timmy asks about this every time, even in trust mode)")
    if data.get("source"):
        lines.append(f"  ⚠ this comes right after untrusted content from {data['source']}")
    return "\n".join(lines) + "\n"


def tty_confirm(*, yes_tier2: bool = False, err: TextIO | None = None) -> ConfirmFn:
    """Answer confirmations on the terminal. ``yes_tier2`` auto-allows plain Tier 2 only:
    never Tier 3 (``require_click``) and never ``always_ask`` (downloads)."""
    from ..safety.confirm import TerminalBroker

    async def answer(data: dict) -> bool:
        out = err or sys.stderr
        out.write(render_confirm(data))
        require_click = bool(data.get("require_click"))
        if yes_tier2 and not require_click and not data.get("always_ask") and int(data.get("tier", 2)) <= 2:
            out.write("  allowed (--yes)\n")
            out.flush()
            return True
        out.flush()
        t = max(1.0, float(data.get("timeout_s", 20)) - 1.0)   # answer before the core gives up
        can_remember = bool(data.get("rememberable"))
        prompt = (f"Type 'yes' to allow, anything else denies ({int(t)} s): " if require_click
                  else f"Allow? [y/N/a = always allow this kind] ({int(t)} s): " if can_remember
                  else f"Allow? [y/N] ({int(t)} s): ")
        ans = await _tty_line(prompt, t)
        if can_remember and ans is not None and ans.strip().casefold() in ("a", "always"):
            out.write(f"  allowed, and won't ask again for: {data.get('rule')}\n")
            out.flush()
            return "always"
        ok = TerminalBroker.accepts(ans, require_click)
        out.write("  (no answer in time: denied)\n" if ans is None else ("" if ok else "  denied\n"))
        out.flush()
        return ok

    return answer


def tty_takeover(*, err: TextIO | None = None) -> TakeoverFn:
    async def answer(data: dict) -> bool:
        out = err or sys.stderr
        where = f"\n  page: {data['url']}" if data.get("url") else ""
        out.write(f"\n── Timmy needs you in the browser window: {data.get('reason', '')}.{where}\n"
                  f"  Do what the page needs (log in, solve the check), then come back here.\n")
        out.flush()
        t = max(1.0, float(data.get("timeout_s", 600)) - 1.0)
        ans = await _tty_line(f"Press Enter when done (or type 'stop') ({int(t)} s): ", t)
        return ans is not None and ans.strip().casefold() not in ("stop", "s", "cancel", "q", "quit", "no", "n")

    return answer


async def deny_all(data: dict) -> bool:
    return False


# ---------------------------------------------------------------- printing

def _short(v: Any, n: int = 160) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


class _Printer:
    def __init__(self, err: TextIO):
        self.err = err
        self.mid_line = False

    def line(self, s: str) -> None:
        if self.mid_line:
            self.err.write("\n")
            self.mid_line = False
        self.err.write(s + "\n")
        self.err.flush()

    def event(self, msg: dict, mine: bool) -> None:
        kind, d = msg.get("event"), msg.get("data") or {}
        if kind in ("chat_token", "answer_token"):
            self.err.write(str(d.get("text", d.get("token", ""))))
            self.err.flush()
            self.mid_line = True
            return
        if kind == "answer_reset":
            if self.mid_line:                        # nothing on screen: nothing to take back
                self.line(f"  [not the answer] {d.get('why', '')}")
            return
        if kind == "confirm" and "confirm_id" in d:
            if not mine:
                self.line(f"  [confirm] another client's request is asking: {_short(d.get('plain', ''), 100)}")
            return                                   # ours is rendered by the answerer
        if kind == "takeover_request":
            if not mine:
                self.line(f"  [takeover] another client's request needs the user: {d.get('reason', '')}")
            return
        if kind == "confirm_closed":
            if d.get("by") != "answered":
                self.line(f"  [confirm] closed: {d.get('by')}, {'allowed' if d.get('allow') else 'denied'}")
            return
        if kind == "takeover_closed":
            self.line(f"  [takeover] {d.get('by')}")
            return
        if kind == "route":
            self.line(f"[route] {d.get('route')} ({d.get('source', '?')}, {d.get('confidence', '?')}) "
                      f"{_short(d.get('reason', ''), 90)}")
            return
        if kind == "escalation":
            self.line(f"[escalation] {_short(d, 160)}")
            return
        if kind == "shutdown":
            self.line(f"[core] shutting down ({d.get('reason')})")
            return
        if kind == "final":
            return
        try:                                          # the agent loop's own kinds: same lines as `timmy-core run`
            from ..cli import print_event
            if self.mid_line:
                self.err.write("\n")
                self.mid_line = False
            stderr, sys.stderr = sys.stderr, self.err
            try:
                print_event(SimpleNamespace(kind=kind, data=d))
            finally:
                sys.stderr = stderr
        except Exception:
            self.line(f"[{kind}] {_short(d)}")


def format_result(result: dict) -> str:
    final = result.get("final")
    text = result.get("text") or (final or {}).get("summary") or result.get("summary") or ""
    if isinstance(final, dict):
        try:
            from ..cli import format_final
            fa = SimpleNamespace(summary=text, verified=final.get("verified") or [],
                                 not_verified=final.get("not_verified") or [], needs_user=final.get("needs_user"),
                                 steps=final.get("steps", 0), stopped=final.get("stopped"))
            return format_final(fa)
        except Exception:
            pass
    return text


# ---------------------------------------------------------------- the CLI client

async def run_client(text: str, *, socket_path: str | os.PathLike[str] = DEFAULT_SOCKET, modality: str = "text",
                     image: str | None = None, json_mode: bool = False,
                     confirm_fn: ConfirmFn | None = None, takeover_fn: TakeoverFn | None = None,
                     out: TextIO | None = None, err: TextIO | None = None,
                     handle_sigint: bool = True) -> int:
    """Send one request, stream events, answer our own questions. Returns an exit code:
    0 done, 1 failed/stopped, 2 core unreachable or bad request, 130 interrupted (Ctrl-C sends stop)."""
    out = out or sys.stdout
    err = err or sys.stderr
    confirm_fn = confirm_fn or tty_confirm(err=err)
    takeover_fn = takeover_fn or tty_takeover(err=err)
    printer = _Printer(err)
    client: CoreClient

    def emit_json(msg: dict) -> None:
        out.write(json.dumps(msg, ensure_ascii=False) + "\n")
        out.flush()

    async def answer_confirm(d: dict) -> None:
        try:
            ans = await confirm_fn(d)
        except Exception:
            ans = False
        allow, remember = bool(ans), ans == "always"      # confirm_fn may answer "always" (remember this kind)
        with contextlib.suppress(IpcError):
            await client.confirm_reply(d["confirm_id"], allow, remember=remember)

    async def answer_takeover(d: dict) -> None:
        try:
            back = bool(await takeover_fn(d))
        except Exception:
            back = False
        with contextlib.suppress(IpcError):
            await client.takeover_done(cancel=not back, takeover_id=d.get("takeover_id"))

    def on_event(msg: dict) -> Awaitable[None] | None:
        mine = client.conn is not None and msg.get("origin") == client.conn
        if json_mode:
            emit_json(msg)
        else:
            printer.event(msg, mine)
        d = msg.get("data") or {}
        if mine and msg.get("event") == "confirm" and "confirm_id" in d:
            return answer_confirm(d)
        if mine and msg.get("event") == "takeover_request":
            return answer_takeover(d)
        return None

    client = CoreClient(socket_path, on_event=on_event)
    try:
        await client.connect()
    except IpcError as e:
        (emit_json({"ok": False, "error": {"code": e.code, "message": e.message}}) if json_mode
         else print(f"timmy-core client: {e.message}", file=err))
        return 2

    loop = asyncio.get_running_loop()
    interrupted = False
    main = asyncio.current_task()

    def on_sigint() -> None:
        nonlocal interrupted
        if interrupted:                      # second Ctrl-C: leave now
            if main is not None:
                main.cancel()
            return
        interrupted = True
        print("\n[timmy] stopping… (Ctrl-C again to leave without waiting)", file=err, flush=True)
        loop.create_task(client.call("stop", timeout=5.0)).add_done_callback(lambda t: t.cancelled() or t.exception())

    installed = False
    if handle_sigint:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signal.SIGINT, on_sigint)
            installed = True
    try:
        try:
            result = await client.handle(text, modality=modality, image=image)
        except IpcError as e:
            if json_mode:
                emit_json({"ok": False, "error": {"code": e.code, "message": e.message}})
            else:
                printer.line(f"[timmy] {e.code}: {e.message}")
            if interrupted or e.code == "stopped":
                return 130 if interrupted else 1
            return 2 if e.code in ("bad_request", "busy", "unavailable", "unsupported_version") else 1
        except asyncio.CancelledError:
            return 130
        if json_mode:
            emit_json({"ok": True, "result": result})
        else:
            if printer.mid_line:
                err.write("\n")
            out.write(format_result(result) + "\n")
            out.flush()
        final = result.get("final")
        return 0 if not (isinstance(final, dict) and final.get("stopped")) else 1
    finally:
        if installed:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signal.SIGINT)
        await client.close()


__all__ = ["CoreClient", "run_client", "tty_confirm", "tty_takeover", "deny_all", "render_confirm", "format_result"]
