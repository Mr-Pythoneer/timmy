"""Pages must never reach the user's machine or local network, by any path (headless, local only).

Two servers on 127.0.0.1: the allowed one is on ``safety.domains.allow`` as host:port, the canary
is not. The canary counts bare TCP connections and UDP packets, not only HTTP requests, because the
blocked address must see nothing at all.
"""
from __future__ import annotations

import asyncio
import os
import socket
import ssl
import subprocess
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from browser_testsite import CHROMIUM_OK, make_cfg

from timmy_core.browser import Blocked, BrowserError, BrowserSession, netproxy
from timmy_core.browser.netproxy import FilterProxy, local_address

pytestmark = pytest.mark.skipif(not CHROMIUM_OK, reason="Timmy's Chromium isn't installed in PLAYWRIGHT_BROWSERS_PATH")


class Canary:
    """Stands in for a router or a dev server on this Mac. Nothing may ever arrive here."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        self.tcp = socket.create_server(("127.0.0.1", 0))
        self.port = self.tcp.getsockname()[1]
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", self.port))
        threading.Thread(target=self._tcp_loop, daemon=True).start()
        threading.Thread(target=self._udp_loop, daemon=True).start()

    def _tcp_loop(self) -> None:
        while True:
            try:
                c, _ = self.tcp.accept()
            except OSError:
                return
            self.hits.append("tcp connect")
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c: socket.socket) -> None:
        with c:
            c.settimeout(2)
            try:
                data = c.recv(65536)
                self.hits.append("tcp " + data.split(b"\r\n", 1)[0].decode("latin-1"))
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nAccess-Control-Allow-Origin: *\r\n"
                          b"Content-Length: 21\r\nConnection: close\r\n\r\n<h1>router admin</h1>")
            except OSError:
                pass

    def _udp_loop(self) -> None:
        while True:
            try:
                data, _ = self.udp.recvfrom(4096)
            except OSError:
                return
            self.hits.append(f"udp {len(data)} bytes")

    def close(self) -> None:
        self.tcp.close()
        self.udp.close()


class Public:
    """The allowed site: /p?b=<html> serves a page, /r?to=<url>&s=<status> redirects."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        seen = self.seen = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _go(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                seen.append((self.command, self.path, dict(self.headers), body))
                sp = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(sp.query).items()}
                out = b""
                if sp.path == "/r":
                    self.send_response(int(q.get("s", 302)))
                    self.send_header("Location", q["to"])
                    self.send_header("Access-Control-Allow-Origin", "*")
                else:
                    out = q.get("b", "<title>ok</title>ok").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", q.get("t", "text/html"))
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _go  # noqa: N815

            def log_message(self, *a):
                pass
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def canary():
    c = Canary()
    yield c
    c.close()


@pytest.fixture
def public():
    p = Public()
    yield p
    p.close()


@pytest.fixture
async def make(tmp_path: Path, public):
    made = []

    def _make(allow=(), deny=(), **kw) -> BrowserSession:
        cfg = make_cfg(tmp_path, strict_allowlist=False)
        cfg.data["safety"]["domains"].update(allow=[f"127.0.0.1:{public.port}", *allow], deny=list(deny))
        s = BrowserSession(cfg, profile_dir=tmp_path / "profile", workspace=tmp_path / "ws", **kw)
        made.append(s)
        return s
    yield _make
    for s in made:
        await s.close()


VIA = {
    "navigation": None,
    "image": "await new Promise(r => { const i = new Image(); i.onload = i.onerror = r; i.src = URL_; })",
    "fetch": "await fetch(URL_).then(r => r.text()).catch(e => 'failed')",
    "iframe": "await new Promise(r => { const f = document.createElement('iframe'); f.onload = r; f.src = URL_; "
              "document.body.append(f); })",
    "fetch POST 307": "await fetch(URL_ + '&s=307', {method: 'POST', body: 'x'}).catch(e => 'failed')",
    "stylesheet": "await new Promise(r => { const l = document.createElement('link'); l.rel = 'stylesheet'; "
                  "l.onload = l.onerror = r; l.href = URL_; document.head.append(l); })",
    "worker fetch": "await new Promise(r => { const w = new Worker(URL.createObjectURL(new Blob(["
                    "`fetch('${URL_}').then(() => postMessage(1), () => postMessage(0))`]))); w.onmessage = r; })",
}


@pytest.mark.parametrize("hops", [1, 3])
@pytest.mark.parametrize("via", list(VIA))
async def test_redirect_to_a_blocked_address_sends_nothing(make, public, canary, via, hops):
    from urllib.parse import quote
    s = make()
    url = f"http://127.0.0.1:{canary.port}/{via.replace(' ', '-')}"
    for _ in range(hops):
        url = f"{public.base}/r?to={quote(url, safe='')}"
    if VIA[via] is None:
        with pytest.raises(Blocked, match="it leads to .*local-network"):
            await s.open(url)
    else:
        await s.open(public.base + "/p")
        await asyncio.wait_for(s.page.evaluate("async (URL_) => { " + VIA[via] + " }", url), 10)
    await asyncio.sleep(0.3)
    assert sum(p.startswith("/r?") for _, p, _, _ in public.seen) == hops    # the redirects were followed
    assert canary.hits == []
    assert any(f":{canary.port}/" in u and "local-network" in why for u, why in s.blocked_requests)


DIRECT = {
    "websocket": "await new Promise(r => { const w = new WebSocket(`ws://127.0.0.1:${PORT}/ws`); "
                 "w.onopen = w.onerror = w.onclose = r; })",
    "shared worker": "await new Promise(r => { const w = new SharedWorker(URL.createObjectURL(new Blob(["
                     "`onconnect = e => fetch('http://127.0.0.1:${PORT}/sw', {mode: 'no-cors'})"
                     ".then(() => e.ports[0].postMessage(1), () => e.ports[0].postMessage(0))`]))); "
                     "w.port.onmessage = r; w.onerror = r; setTimeout(r, 3000); })",
    "eventsource": "await new Promise(r => { const e = new EventSource(`http://127.0.0.1:${PORT}/es`); "
                   "e.onopen = r; e.onerror = () => { e.close(); r(); }; })",
    "webtransport": "try { const t = new WebTransport(`https://127.0.0.1:${PORT}/wt`); "
                    "await Promise.race([t.ready, new Promise(r => setTimeout(r, 2500))]); } catch (e) {}",
    "webrtc stun": "const pc = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.1:${PORT}`}]}); "
                   "pc.createDataChannel('x'); await pc.setLocalDescription(await pc.createOffer()); "
                   "await new Promise(r => setTimeout(r, 2500));",
    "webrtc turn tcp": "const pc = new RTCPeerConnection({iceServers: [{urls: `turn:127.0.0.1:${PORT}?transport=tcp`, "
                       "username: 'u', credential: 'p'}]}); pc.createDataChannel('x'); "
                       "await pc.setLocalDescription(await pc.createOffer()); "
                       "await new Promise(r => setTimeout(r, 2500));",
    "webrtc peer": "const pc = new RTCPeerConnection(); pc.createDataChannel('x'); "
                   "const o = await pc.createOffer(); await pc.setLocalDescription(o); "
                   "const b = new RTCPeerConnection(); await b.setRemoteDescription(o); "
                   "await b.setLocalDescription(await b.createAnswer()); "
                   "await pc.setRemoteDescription(b.localDescription); "
                   "await pc.addIceCandidate({sdpMid: '0', sdpMLineIndex: 0, "
                   "candidate: `candidate:1 1 udp 2122260223 127.0.0.1 ${PORT} typ host`}); "
                   "await new Promise(r => setTimeout(r, 2500));",
}


@pytest.mark.parametrize("via", list(DIRECT))
async def test_other_ways_out_send_nothing(make, public, canary, via):
    s = make()
    await s.open(public.base + "/p")
    await asyncio.wait_for(s.page.evaluate("async (PORT) => { " + DIRECT[via] + " }", canary.port), 15)
    await asyncio.sleep(0.3)
    assert canary.hits == []


async def test_the_full_browser_sends_no_udp_either(make, public, canary, monkeypatch):
    """The window the user sees runs the full Chromium, which reads another WebRTC flag than the
    headless shell the other tests use. Still headless here."""
    if not list(Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).glob("chromium-*")):
        pytest.skip("only the headless shell is installed")
    from playwright.async_api import BrowserType
    launch = BrowserType.launch_persistent_context
    monkeypatch.setattr(BrowserType, "launch_persistent_context",
                        lambda self, *a, **kw: launch(self, *a, channel="chromium", **kw))
    s = make()
    await s.open(public.base + "/p")
    for via in DIRECT:
        await asyncio.wait_for(s.page.evaluate("async (PORT) => { " + DIRECT[via] + " }", canary.port), 15)
        assert canary.hits == [], via


async def test_https_goes_through_untouched_and_its_redirects_are_checked(make, public, canary, tmp_path, monkeypatch):
    """The usual shape of the attack: an https page that answers 302 to a local address."""
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    try:
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                        "/CN=127.0.0.1", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("no openssl to make a test certificate")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    public.httpd.socket = tls.wrap_socket(public.httpd.socket, server_side=True)
    from playwright.async_api import BrowserType
    launch = BrowserType.launch_persistent_context
    monkeypatch.setattr(BrowserType, "launch_persistent_context",
                        lambda self, *a, **kw: launch(self, *a, ignore_https_errors=True, **kw))
    s = make()
    base = public.base.replace("http:", "https:")
    assert (await s.open(base + "/p"))["status"] == 200
    # the browser saw the server's own certificate: nobody opened the TLS in between
    r = await s.page.goto(base + "/p")
    assert (await r.security_details())["subjectName"] == "127.0.0.1"
    for target in (f"http://127.0.0.1:{canary.port}/", f"https://127.0.0.1:{canary.port}/"):
        with pytest.raises(Blocked, match="it leads to .*local-network"):
            await s.open(f"{base}/r?to={target}")
    assert canary.hits == []


async def test_the_canary_does_hear_an_allowed_page(make, public, canary):
    """Control: the same redirect and WebSocket arrive once the address is on the allow list."""
    s = make(allow=[f"127.0.0.1:{canary.port}"])
    r = await s.open(f"{public.base}/r?to=http://127.0.0.1:{canary.port}/x")
    assert r["url"].endswith("/x") and "tcp GET /x HTTP/1.1" in canary.hits
    canary.hits.clear()
    await s.page.evaluate("async (PORT) => { " + DIRECT["websocket"] + " }", canary.port)
    assert "tcp GET /ws HTTP/1.1" in canary.hits


# ---------------------------------------------------------------- names (no real DNS)

@pytest.fixture
def dns(monkeypatch):
    table: dict[str, list[str]] = {"127.0.0.1": ["127.0.0.1"]}
    asked: list[str] = []

    async def fake(host, port):
        asked.append(host)
        if host not in table:
            raise OSError("no such name")
        return list(table[host])
    monkeypatch.setattr(netproxy, "resolve", fake)
    table["asked"] = asked
    return table


async def test_public_looking_names_that_resolve_home_are_refused(make, public, canary, dns):
    dns["rebind.example"] = ["127.0.0.1"]
    dns["mixed.example"] = ["93.184.216.34", "127.0.0.1"]
    s = make()
    for host in ("rebind.example", "mixed.example"):
        assert s.url_problem(f"http://{host}/") is None                 # nothing wrong with the name itself
        with pytest.raises(Blocked, match="resolves to 127.0.0.1, a local-network address"):
            await s.open(f"http://{host}:{canary.port}/")
        with pytest.raises(Blocked, match="resolves to 127.0.0.1"):
            await s.open(f"{public.base}/r?to=http://{host}:{canary.port}/")
        with pytest.raises(Blocked, match="resolves to 127.0.0.1"):
            await s.open(f"https://{host}:{canary.port}/")
    await s.open(public.base + "/p")
    for via in ("image", "fetch", "iframe"):
        await s.page.evaluate("async (URL_) => { " + VIA[via] + " }", f"http://rebind.example:{canary.port}/")
    with pytest.raises(Blocked, match="resolves to 127.0.0.1"):
        await s.download(f"http://rebind.example:{canary.port}/file")
    assert canary.hits == []


async def test_a_name_that_changes_its_answer_later_is_refused(make, public, canary, dns):
    dns["flip.example"] = ["127.0.0.1"]
    s = make(allow=[f"flip.example:{public.port}"])                     # port-bound: the canary's port isn't allowed
    assert (await s.open(f"http://flip.example:{public.port}/p"))["status"] == 200
    await s.page.evaluate("async (URL_) => { " + VIA["fetch"] + " }", f"http://flip.example:{canary.port}/")
    assert canary.hits == []


async def test_a_name_that_does_not_resolve_says_so(make, public, dns):
    s = make()
    for _ in range(5):                                                  # and the next page still opens
        with pytest.raises(BrowserError, match="gone.example doesn't resolve"):
            await s.open("https://gone.example/")
        assert (await s.open(public.base + "/p"))["status"] == 200


async def test_deny_list_covers_redirects(make, public, dns):
    s = make(deny=["evil.example"])
    with pytest.raises(Blocked, match="deny list"):
        await s.open(f"{public.base}/r?to=http://www.evil.example/")
    assert "www.evil.example" not in dns["asked"]                       # not even looked up


@pytest.mark.parametrize("addr", ["127.0.0.1", "127.9.9.9", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.1.1",
                                  "100.64.0.1", "0.0.0.0", "224.0.0.251", "255.255.255.255", "::1", "::", "fe80::1%en0",
                                  "fd00::1", "ff02::fb", "::ffff:127.0.0.1", "64:ff9b::10.0.0.1", "not an address"])
def test_local_addresses(addr):
    assert local_address(["93.184.216.34", addr]) == addr


def test_public_addresses():
    assert local_address(["93.184.216.34", "2606:4700::1111"]) is None


# ---------------------------------------------------------------- the proxy itself

async def test_session_proxy_is_private_and_ends_with_the_session(make, public):
    import psutil
    s = make()
    await s.open(public.base + "/p")
    port, password = s._proxy.port, s._proxy.password
    listening = [c.laddr for c in psutil.Process().net_connections("tcp") if c.status == "LISTEN" and c.laddr.port == port]
    assert [a.ip for a in listening] == ["127.0.0.1"]
    cmdlines = [" ".join(p.cmdline()) for p in psutil.Process().children(recursive=True)]
    assert any(str(port) in c for c in cmdlines) and not any(password in c for c in cmdlines)
    assert await s.page.evaluate("navigator.webdriver") is True         # still honestly an automated browser
    with pytest.raises(Blocked):
        await s.open(f"{public.base}/r?to=http://127.0.0.1:{port}/")     # not a way in either
    await s.close()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_requests_arrive_unchanged(make, public):
    s = make()
    await s.open(public.base + "/p")
    await s.page.evaluate("async () => (await fetch('/p?x=1', {method: 'POST', body: 'a'.repeat(300000)})).text()")
    method, path, headers, body = next(r for r in public.seen if r[0] == "POST")
    assert path == "/p?x=1" and body == b"a" * 300000
    assert headers["Host"] == f"127.0.0.1:{public.port}"
    assert not {h.lower() for h in headers} & {"proxy-authorization", "proxy-connection", "via", "forwarded",
                                               "x-forwarded-for"}
    r = await s.download(public.base + "/p?b=file")
    assert Path(r["path"]).read_text() == "file"
    assert not any(h.lower().startswith("proxy-") for _, _, hs, _ in public.seen for h in hs)


@pytest.fixture
async def proxy(public):
    checked = []

    def check(scheme, host, port):
        checked.append((scheme, host, port))
        return (None, True) if port == public.port else ("no", False)
    p = FilterProxy(check)
    p.checked = checked
    await p.start()
    yield p
    p.stop()


async def _talk(proxy, data: bytes, *, auth: str | None = None) -> bytes:
    if auth is None:
        auth = proxy._auth.decode()
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(data.replace(b"AUTH", f"Proxy-Authorization: {auth}".encode() if auth else b"X: y"))
    out = b""
    try:
        out = await asyncio.wait_for(r.read(), 5)
    except ConnectionError:
        pass
    w.close()
    return out


async def test_other_programs_cannot_use_the_proxy(proxy, public):
    for auth in ("", "Basic dGltbXk6d3Jvbmc=", "Bearer x"):
        for req in (f"GET {public.base}/p HTTP/1.1\r\nAUTH\r\n\r\n", f"CONNECT 127.0.0.1:{public.port} HTTP/1.1\r\nAUTH\r\n\r\n"):
            assert (await _talk(proxy, req.encode(), auth=auth)).startswith(b"HTTP/1.1 407 ")
    assert proxy.checked == [] and public.seen == []


async def test_one_request_per_connection(proxy, public, canary):
    """A second request on the same socket is not passed on, wherever it says it's going."""
    first = f"GET {public.base}/p HTTP/1.1\r\nHost: a\r\nAUTH\r\n\r\n"
    second = f"GET http://127.0.0.1:{canary.port}/x HTTP/1.1\r\nHost: b\r\nAUTH\r\n\r\n"
    await _talk(proxy, (first + second).encode())
    assert len(public.seen) <= 1 and canary.hits == []


@pytest.mark.parametrize("req", [
    "GET /p HTTP/1.1\r\nAUTH\r\n\r\n",                                          # not a proxy request
    "GET ftp://127.0.0.1:PORT/ HTTP/1.1\r\nAUTH\r\n\r\n",
    "CONNECT 127.0.0.1 HTTP/1.1\r\nAUTH\r\n\r\n",
    "CONNECT 127.0.0.1:99999 HTTP/1.1\r\nAUTH\r\n\r\n",
    "POST http://127.0.0.1:PORT/p HTTP/1.1\r\nTransfer-Encoding: chunked\r\nAUTH\r\n\r\n0\r\n\r\n",
    "POST http://127.0.0.1:PORT/p HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 9\r\nAUTH\r\n\r\nabc",
    "nonsense\r\n\r\n",
])
async def test_odd_requests_get_nothing(proxy, public, req):
    assert await _talk(proxy, req.replace("PORT", str(public.port)).encode()) == b""
    assert public.seen == []


async def test_connects_to_the_address_it_checked(public, monkeypatch):
    """One lookup per connection: the checked answer is the one used (a second lookup could differ)."""
    answers = [["127.0.0.1"], ["10.0.0.1"]]

    async def once(host, port):
        return answers.pop(0)
    monkeypatch.setattr(netproxy, "resolve", once)
    p = FilterProxy(lambda *a: (None, True))
    await p.start()
    try:
        out = await _talk(p, f"GET http://x.example:{public.port}/p HTTP/1.1\r\nHost: x\r\nAUTH\r\n\r\n".encode())
        assert out.startswith(b"HTTP/1.1 200") and answers == [["10.0.0.1"]]
    finally:
        p.stop()


async def test_a_dead_first_address_does_not_hold_things_up(public, monkeypatch):
    real = asyncio.open_connection

    async def fake(host, port, **kw):
        if host == "203.0.113.1":
            await asyncio.sleep(60)
        return await real(host, port, **kw)
    monkeypatch.setattr(netproxy.asyncio, "open_connection", fake)
    _, w = await asyncio.wait_for(FilterProxy._first("x", ["203.0.113.1", "127.0.0.1"], public.port), 3)
    w.close()
