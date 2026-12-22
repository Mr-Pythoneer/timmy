"""FilterProxy: the only way out of Timmy's Chromium.

Playwright's route handler sees the first URL of a request and nothing after it: redirected
requests are continued inside the driver without asking, and WebSockets, shared workers and
WebTransport never show up there (measured, tests/test_browser_network.py). So the check that has to
hold sits where the connections are made. Chromium is started with this proxy, and with DNS and
WebRTC's own UDP switched off, and every connection it wants passes ``check(scheme, host, port)`` here.

- The proxy resolves the name itself, refuses it if any address is local, and connects to the very
  address it checked, so a name can't change its answer in between (DNS rebinding).
- HTTPS and WebSockets are CONNECT tunnels: bytes are copied, TLS is never opened.
- Plain HTTP carries one request per connection, so a second request on the same socket can't ride
  along to a host that wasn't checked.
- It listens on 127.0.0.1, on a random port, and wants a random password made for this session, so other
  programs on the Mac can't use it. Playwright hands Chromium the password over its own pipe; it is
  never on a command line.
- Nothing is added to a request (no Via, no X-Forwarded-For). A refused connection is closed without
  an answer, so nothing from the proxy ever shows up as a page of the blocked site.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import re
import secrets
import socket
from typing import Callable
from urllib.parse import urlsplit

from ..safety.policy import _ip_is_local

HEAD_LIMIT = 256 * 1024          # request line + headers (Chromium itself stops at 256 KB)
HEAD_TIMEOUT_S = 30
CONNECT_TIMEOUT_S = 15
STAGGER_S = 0.25                 # wait this long for one address before also trying the next
CHUNK = 64 * 1024

# (reason it is refused or None, may the name resolve to a local address)
Check = Callable[[str, str, int], "tuple[str | None, bool]"]


class Refused(Exception):
    """The policy says no."""


class Unreachable(Exception):
    """Allowed, but the name doesn't resolve or nobody answers."""


async def resolve(host: str, port: int) -> list[str]:
    """Every address of ``host``. Tests replace this one function to fake DNS."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


def local_address(addrs: list[str]) -> str | None:
    """The first address that is on this machine or the local network."""
    for a in addrs:
        try:
            if _ip_is_local(ipaddress.ip_address(a.split("%", 1)[0])):
                return a
        except ValueError:
            return a
    return None


class FilterProxy:
    def __init__(self, check: Check, on_refused: Callable[[str, str], None] | None = None):
        self._check = check
        self._on_refused = on_refused
        self.username = "timmy"
        self.password = secrets.token_urlsafe(32)
        self._auth = b"Basic " + base64.b64encode(f"{self.username}:{self.password}".encode())
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()
        self.port = 0
        self.failures: dict[tuple[str, int], Exception] = {}    # why the last try of host:port failed

    @property
    def server(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0, limit=HEAD_LIMIT)
        self.port = self._server.sockets[0].getsockname()[1]

    def stop(self) -> None:
        """Stop listening and drop every open connection."""
        if self._server is not None:
            self._server.close()
            self._server = None
        for t in list(self._tasks):
            t.cancel()

    # ------------------------------------------------------------ one connection
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except asyncio.CancelledError:
            writer.transport.abort()                        # stop() was called
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            pass                                            # a broken client or server: just hang up
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(HEAD_TIMEOUT_S):
            head = await reader.readuntil(b"\r\n\r\n")
        request, *lines = head[:-4].split(b"\r\n")
        method, target, version = request.split(b" ")
        headers = [(k.strip().lower(), v.strip(), raw) for raw in lines for k, _, v in [raw.partition(b":")]]
        given = next((v for k, v, _ in headers if k == b"proxy-authorization"), b"")
        if not hmac.compare_digest(given, self._auth):
            writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="timmy"\r\n'
                         b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return

        tunnel = method == b"CONNECT"
        text = target.decode("ascii")
        sp = urlsplit("//" + text if tunnel else text)
        host, port = sp.hostname or "", sp.port
        if tunnel:
            if not host or port is None:
                return
            url = f"https://{text}/"
        else:
            if sp.scheme != "http" or not host:
                return
            port, url = port or 80, text
        try:
            up_reader, up_writer = await self._connect("https" if tunnel else "http", host, port)
        except (Refused, Unreachable) as e:
            self._remember(host, port, e)
            if isinstance(e, Refused) and self._on_refused:
                self._on_refused(url, str(e))
            return
        self.failures.pop((host, port), None)
        try:
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await self._relay(reader, writer, up_reader, up_writer, None)
                return
            if any(k == b"transfer-encoding" for k, _, _ in headers):
                return                                      # Chromium never sends one over HTTP/1.1
            lengths = {v for k, v, _ in headers if k == b"content-length"} or {b"0"}
            if len(lengths) != 1 or not all(v.isdigit() for v in lengths):
                return
            path = re.sub(r"^[^:]+://[^/?#]*", "", text) or "/"
            path = path if path.startswith("/") else "/" + path
            keep = [raw for k, _, raw in headers if k not in
                    (b"proxy-authorization", b"proxy-connection", b"connection", b"keep-alive")]
            up_writer.write(b"\r\n".join([b"%s %s %s" % (method, path.encode("ascii"), version), *keep,
                                          b"Connection: close", b"", b""]))
            await self._relay(reader, writer, up_reader, up_writer, int(lengths.pop()))
        finally:
            up_writer.close()

    def _remember(self, host: str, port: int, e: Exception) -> None:
        self.failures.pop((host, port), None)
        self.failures[(host, port)] = e
        if len(self.failures) > 200:
            self.failures.pop(next(iter(self.failures)))

    # ------------------------------------------------------------ connecting
    async def _connect(self, scheme: str, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        problem, may_be_local = self._check(scheme, host, port)
        if problem:
            raise Refused(problem)
        try:
            addrs = await resolve(host, port)
        except (OSError, UnicodeError) as e:
            raise Unreachable(f"the name {host} doesn't resolve") from e
        if not may_be_local and (bad := local_address(addrs)):
            raise Refused(f"{host} resolves to {bad}, a local-network address")
        if port == self.port and local_address(addrs):
            raise Refused("that is Timmy's own browser proxy")
        return await self._first(host, addrs, port)

    @staticmethod
    async def _first(host: str, addrs: list[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to whichever checked address answers first, starting them a little apart."""
        waiting: set[asyncio.Task] = set()
        won = None
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                left = list(addrs)
                while won is None and (left or waiting):
                    if left:
                        waiting.add(asyncio.create_task(asyncio.open_connection(left.pop(0), port)))
                    done, waiting = await asyncio.wait(waiting, timeout=STAGGER_S if left else None,
                                                       return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        if t.exception() is None:
                            if won is None:
                                won = t.result()
                            else:
                                t.result()[1].close()
        except TimeoutError:
            pass
        finally:
            for t in waiting:
                t.add_done_callback(lambda t: t.cancelled() or t.exception() or t.result()[1].close())
                t.cancel()
        if won is None:
            raise Unreachable(f"{host} doesn't answer on port {port}")
        return won

    # ------------------------------------------------------------ copying
    @staticmethod
    async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, up_reader: asyncio.StreamReader,
                     up_writer: asyncio.StreamWriter, body: int | None) -> None:
        """Copy both ways until the server hangs up or the client does. ``body``: how many request bytes
        may go up (None: a tunnel, no limit); anything the client sends after them ends the connection."""
        async def up() -> None:
            left = body
            while left is None or left > 0:
                data = await reader.read(CHUNK if left is None else min(CHUNK, left))
                if not data:
                    return
                up_writer.write(data)
                await up_writer.drain()
                if left is not None:
                    left -= len(data)
            await reader.read(1)

        async def down() -> None:
            while data := await up_reader.read(CHUNK):
                writer.write(data)
                await writer.drain()

        tasks = [asyncio.create_task(up()), asyncio.create_task(down())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


__all__ = ["FilterProxy", "Refused", "Unreachable", "resolve", "local_address"]
