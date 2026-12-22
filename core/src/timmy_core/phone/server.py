"""The web server a phone talks to.

It listens on 127.0.0.1 and nowhere else. A phone reaches it through your own private network (Tailscale), which also adds
the encryption. So a request has to pass, in this order:
  1. it names this Mac (Host), so a web page elsewhere can't trick a browser into talking to it (DNS rebinding);
  2. it's encrypted, unless it comes from this Mac itself;
  3. anything that does something comes from our own page (Origin) as JSON, so another site can't send it for you (CSRF);
  4. it carries the token of a paired phone. Only the page itself and pairing work without one.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import time
from collections import deque
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .devices import Devices
from .link import Link

log = logging.getLogger("timmy.phone")
HERE = Path(__file__).parent
LOOPBACK = {"127.0.0.1", "localhost"}
MAX_BODY, MAX_TEXT, HEARTBEAT_S, YEAR_S = 20_000, 4000, 15.0, 365 * 86400
PAIR_TRIES, PAIR_WINDOW_S = 10, 60.0
FILES = {"/": ("page.html", "text/html; charset=utf-8"), "/page.js": ("page.js", "text/javascript; charset=utf-8"),
         "/page.css": ("page.css", "text/css; charset=utf-8"), "/icon.png": ("icon.png", "image/png"),
         "/app.webmanifest": ("app.webmanifest", "application/manifest+json")}
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
                               "manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
}


class No(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status, self.why = status, why


class Door:
    def __init__(self, devices: Devices, link: Link, hosts=lambda name: False, buttons=()):
        """hosts(name) says whether a phone may use that name for this Mac."""
        self.devices, self.link, self.hosts = devices, link, hosts
        self.buttons = [{"label": str(b["label"])[:40], "say": str(b["say"])[:MAX_TEXT]} for b in buttons if b.get("label") and b.get("say")][:12]
        self.pairings: deque[float] = deque()

    # ---- who's there

    def _place(self, r: Request) -> tuple[bool, str]:
        """(encrypted, our own address as that browser sees it)"""
        host = r.headers.get("host", "").lower()
        name = host.rsplit(":", 1)[0] if ":" in host else host
        if name in LOOPBACK:
            # Tailscale's proxy also connects from this Mac, but it says which name the phone used.
            if "x-forwarded-for" in r.headers or "x-forwarded-host" in r.headers:
                raise No(421, "That address isn't Timmy's.")
            return False, f"http://{host}"
        if not self.hosts(name):
            raise No(421, "That address isn't Timmy's.")
        if r.headers.get("x-forwarded-proto", "").lower() != "https":
            raise No(403, "Use the https address.")
        return True, f"https://{host}"

    @staticmethod
    def _cookie(encrypted: bool) -> str:
        return "__Host-timmy" if encrypted else "timmy"

    def _device(self, r: Request) -> dict:
        encrypted, _ = self._place(r)
        found = self.devices.find(r.cookies.get(self._cookie(encrypted)))
        if not found:
            raise No(401, "This phone isn't paired.")
        return found

    async def _sent(self, r: Request) -> dict:
        """What our own page sent. Anybody else's is refused."""
        _, ours = self._place(r)
        if r.headers.get("origin", "").lower() != ours:
            raise No(403, "That didn't come from Timmy's page.")
        if r.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise No(415, "JSON only.")
        body = b""
        async for piece in r.stream():
            body += piece
            if len(body) > MAX_BODY:
                raise No(413, "That's too long.")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise No(400, "That isn't what Timmy expects.")
        return data

    # ---- pages

    async def file(self, r: Request) -> Response:
        self._place(r)
        name, kind = FILES[r.url.path]
        return Response((HERE / name).read_bytes(), media_type=kind)

    async def pair(self, r: Request) -> Response:
        data = await self._sent(r)
        encrypted, _ = self._place(r)
        now = time.monotonic()
        while self.pairings and now - self.pairings[0] > PAIR_WINDOW_S:
            self.pairings.popleft()
        if len(self.pairings) >= PAIR_TRIES:
            raise No(429, "Too many tries. Wait a minute.")
        self.pairings.append(now)
        token = self.devices.redeem(str(data.get("code", "")), str(data.get("name", "")))
        if not token:
            raise No(403, "That code is wrong or too old. Get a new one on your Mac.")
        log.info("a phone was paired")
        out = JSONResponse({"ok": True})
        out.set_cookie(self._cookie(encrypted), token, max_age=YEAR_S, path="/", secure=encrypted, httponly=True, samesite="strict")
        return out

    async def state(self, r: Request) -> Response:
        d = self._device(r)
        return JSONResponse({**self.link.state(), "name": d["name"], "buttons": self.buttons})

    async def ask(self, r: Request) -> Response:
        self._device(r)
        text = str((await self._sent(r)).get("text", "")).strip()
        if not text or len(text) > MAX_TEXT:
            raise No(400, "Say something first." if not text else "That's too long.")
        if not self.link.ask(text):
            raise No(409, "Timmy is still on the last one.")
        return JSONResponse({"ok": True}, 202)

    async def stop(self, r: Request) -> Response:
        self._device(r)
        await self._sent(r)
        await self.link.stop()
        return JSONResponse({"ok": True})

    async def confirm(self, r: Request) -> Response:
        d = self._device(r)
        data = await self._sent(r)
        which, allow = data.get("confirm_id"), data.get("allow")
        if not isinstance(which, str) or not isinstance(allow, bool):
            raise No(400, "That isn't what Timmy expects.")
        if not await self.link.answer(which, allow):
            raise No(409, "That question is already over.")
        log.info("a question was answered %s from phone %s", "yes" if allow else "no", d["id"])
        return JSONResponse({"ok": True})

    async def leave(self, r: Request) -> Response:
        d = self._device(r)
        await self._sent(r)
        self.devices.remove(d["id"])
        return JSONResponse({"ok": True})

    async def events(self, r: Request) -> Response:
        self._device(r)
        token = r.cookies.get(self._cookie(self._place(r)[0]))
        q = self.link.watch()

        async def stream():
            try:
                yield b"retry: 2000\n\n" + self._line({"kind": "state", **self.link.state()})
                while q in self.link.watchers:
                    try:
                        event = await asyncio.wait_for(q.get(), HEARTBEAT_S)
                    except TimeoutError:
                        event = None
                    if not self.devices.find(token):        # removed on the Mac while it was watching
                        yield self._line({"kind": "out"})
                        return
                    yield self._line(event) if event else b": still here\n\n"
            finally:
                self.link.watchers.discard(q)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @staticmethod
    def _line(event: dict) -> bytes:
        return b"data: " + json.dumps(event, ensure_ascii=False, default=str).encode() + b"\n\n"

    # ---- the app

    def app(self) -> Starlette:
        def safe(work):
            async def run(r: Request) -> Response:
                try:
                    out = await work(r)
                except No as e:
                    out = JSONResponse({"error": e.why}, e.status)
                for k, v in HEADERS.items():
                    out.headers[k] = v
                return out
            return run

        @contextlib.asynccontextmanager
        async def life(_app):
            looking = asyncio.create_task(self.link.look())
            try:
                yield
            finally:
                looking.cancel()
                await self.link.close()

        posts = {"/pair": self.pair, "/ask": self.ask, "/stop": self.stop, "/confirm": self.confirm, "/leave": self.leave}
        return Starlette(lifespan=life, routes=[
            *(Route(p, safe(self.file), methods=["GET"]) for p in FILES),
            Route("/state", safe(self.state), methods=["GET"]), Route("/events", safe(self.events), methods=["GET"]),
            *(Route(p, safe(f), methods=["POST"]) for p, f in posts.items())])


async def serve(door: Door, port: int, *, until_stdin_closes: bool = False) -> None:
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(door.app(), host="127.0.0.1", port=port, log_level="warning", access_log=False,
                                           proxy_headers=False, server_header=False, timeout_graceful_shutdown=1))
    if until_stdin_closes:                  # the app holds the other end, so this can't outlive it, even after a crash
        loop = asyncio.get_running_loop()

        def wait() -> None:
            sys.stdin.buffer.read()
            loop.call_soon_threadsafe(setattr, server, "should_exit", True)
        import threading
        threading.Thread(target=wait, daemon=True).start()
    await server.serve()
