"""Timmy on your phone: the real web server and the real line to the core, with a pretend session behind them."""
import asyncio
import json
import socket
import stat
import time

import httpx
import pytest
from ipc_fakes import confirm_request, echo, make_server, sock_path  # noqa: F401

from timmy_core.phone.devices import CODE_LASTS_S, GUESSES, Devices
from timmy_core.phone.link import Link
from timmy_core.phone.server import Door
from timmy_core.phone.tailnet import Hosts

NAME = "my-mac.tail1234.ts.net"
FROM_TAILSCALE = {"Host": NAME, "X-Forwarded-Proto": "https", "X-Forwarded-For": "100.64.0.9", "Origin": f"https://{NAME}"}


# ---- who gets in

def test_a_code_works_once(tmp_path):
    d = Devices(tmp_path / "phone")
    code = d.new_code()
    token = d.redeem(code.lower().replace("-", " "), "My\nphone")
    assert d.find(token)["name"] == "My phone"
    assert d.redeem(code, "again") is None
    assert d.find(token + "x") is None and d.find("") is None and d.find(None) is None


def test_a_code_dies_of_old_age_and_wrong_guesses(tmp_path, monkeypatch):
    d = Devices(tmp_path)
    code = d.new_code()
    now = time.time()
    monkeypatch.setattr("timmy_core.phone.devices.time.time", lambda: now + CODE_LASTS_S + 1)
    assert d.redeem(code, "late") is None
    monkeypatch.undo()
    code = d.new_code()
    for _ in range(GUESSES):
        assert d.redeem("AAAA-AAAA", "guess") is None
    assert d.redeem(code, "right, but too late") is None


def test_a_new_code_ends_the_old_one(tmp_path):
    d = Devices(tmp_path)
    old, new = d.new_code(), d.new_code()
    assert d.redeem(old, "x") is None
    assert d.redeem(new, "x")


def test_nothing_on_disk_lets_you_in(tmp_path):
    d = Devices(tmp_path / "phone")
    code = d.new_code()
    waiting = (d.folder / "code.json").read_text()
    token = d.redeem(code, "x")
    kept = (d.folder / "devices.json").read_text()
    assert code.replace("-", "") not in waiting and token not in kept
    assert d.find(json.loads(kept)[0]["token"]) is None       # the fingerprint isn't a key
    assert stat.S_IMODE(d.folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((d.folder / "devices.json").stat().st_mode) == 0o600
    (d.folder / "devices.json").write_text("{broken")
    assert d.find(token) is None


def test_timmy_cannot_let_a_phone_in_himself(tmp_path):
    from timmy_core.safety.policy import Action, Policy, Proposal, Tier
    from timmy_core.config import load_config
    p = Policy(load_config(user_path=tmp_path / "none.yaml"), workspace=tmp_path, trust_mode=True)
    for command in ("timmy-core phone pair", "uv run timmy-core phone pair --json", "cat ~/.timmy/state/phone/devices.json",
                    "echo '[]' > ~/.timmy/state/phone/devices.json", "python -m timmy_core.cli phone pair"):
        assert p.decide(Proposal(tool="run_shell", args={"command": command}, tier_hint=Tier.READ)).action is Action.BLOCK, command


# ---- the web side

@pytest.fixture
async def phone(make_server, sock_path, tmp_path):  # noqa: F811
    """start(script) -> (door, browser): a browser on this Mac that isn't paired yet."""
    import uvicorn
    running = []

    async def start(script=None, core=True, **kw):
        if core:
            await make_server(script)
        door = Door(Devices(tmp_path / "phone"), Link(sock_path, **kw), Hosts([NAME]), [{"label": "Hi", "say": "hi"}, {"label": "broken"}])
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(door.app(), log_level="error", access_log=False, proxy_headers=False,
                                               server_header=False, timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[s]))
        while not server.started:
            await asyncio.sleep(0.01)
        browser = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers={"Origin": f"http://127.0.0.1:{port}"})
        running.append((server, task, browser))
        return door, browser

    yield start
    for server, task, browser in running:
        await browser.aclose()
        server.should_exit = True
        await task


async def paired(door, browser):
    r = await browser.post("/pair", json={"code": door.devices.new_code(), "name": "Test phone"})
    assert r.status_code == 200
    return r


async def hear(browser, until, did=None):
    """Reads what the page would hear, until until(event). did() runs once it's listening."""
    out = []
    async with asyncio.timeout(8), browser.stream("GET", "/events", timeout=None) as r:
        assert r.status_code == 200
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            out.append(json.loads(line[6:]))
            if did:
                work, did = did, None
                await work()
            if until(out[-1]):
                return out


async def test_without_pairing_there_is_only_the_page(phone):
    door, browser = await phone()
    for path in ("/", "/page.js", "/page.css", "/icon.png", "/app.webmanifest"):
        r = await browser.get(path)
        assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"], path
    for path in ("/state", "/events"):
        assert (await browser.get(path)).status_code == 401
    for path in ("/ask", "/stop", "/confirm", "/leave"):
        assert (await browser.post(path, json={"text": "hi"})).status_code == 401
    assert (await browser.get("/devices.py")).status_code == 404
    assert (await browser.get("/../devices.py")).status_code == 404


async def test_ask_and_hear_the_answer(phone):
    door, browser = await phone()
    await paired(door, browser)
    state = (await browser.get("/state")).json()
    assert state["name"] == "Test phone" and state["buttons"] == [{"label": "Hi", "say": "hi"}] and not state["busy"]
    heard = await hear(browser, lambda e: e["kind"] == "answer", lambda: browser.post("/ask", json={"text": " hello "}))
    assert [e["kind"] for e in heard if e["kind"] in ("state", "you", "answer")] == ["state", "you", "answer"]
    assert heard[-1]["text"] == "echo: hello" and heard[-1]["ok"]
    assert [m["text"] for m in (await browser.get("/state")).json()["said"]] == ["hello", "echo: hello"]


async def test_the_core_hears_it_came_from_a_phone(phone, make_server, sock_path):  # noqa: F811
    _, session = await make_server()
    door, browser = await phone(core=False)
    await paired(door, browser)
    await hear(browser, lambda e: e["kind"] == "answer", lambda: browser.post("/ask", json={"text": "hello"}))
    assert session.calls[0][1]["via"] == "phone"


@pytest.mark.parametrize("allow", [True, False])
async def test_a_question_shows_exactly_what_and_is_answered_once(phone, allow):
    async def script(session, text, kw):
        session.results.append(await session.broker.ask(confirm_request(tier=3, require_click=True), 5))
        return await echo(session, text, kw)

    door, browser = await phone(script)
    await paired(door, browser)
    asked = (await hear(browser, lambda e: e["kind"] == "ask", lambda: browser.post("/ask", json={"text": "delete it"})))[-1]
    assert asked["tier"] == 3 and asked["require_click"] and asked["plain"] and asked["left_s"] <= 5
    assert (await browser.get("/state")).json()["asks"][0]["confirm_id"] == asked["confirm_id"]     # a page opened later sees it too
    assert (await browser.post("/ask", json={"text": "another"})).status_code == 409
    for bad in ({"confirm_id": asked["confirm_id"]}, {"confirm_id": asked["confirm_id"], "allow": "yes"}, {"allow": True}, {"confirm_id": 1, "allow": 1}):
        assert (await browser.post("/confirm", json=bad)).status_code == 400
    assert (await browser.post("/confirm", json={"confirm_id": "nope", "allow": True})).status_code == 409
    over = (await hear(browser, lambda e: e["kind"] == "ask_over",
                       lambda: browser.post("/confirm", json={"confirm_id": asked["confirm_id"], "allow": allow})))[-1]
    assert over["allow"] is allow
    assert (await browser.post("/confirm", json={"confirm_id": asked["confirm_id"], "allow": True})).status_code == 409


async def test_stop(phone):
    async def script(session, text, kw):
        await asyncio.sleep(30)

    door, browser = await phone(script)
    await paired(door, browser)
    await hear(browser, lambda e: e["kind"] == "you", lambda: browser.post("/ask", json={"text": "slow"}))
    await asyncio.sleep(0.2)
    end = (await hear(browser, lambda e: e["kind"] == "answer", lambda: browser.post("/stop", json={})))[-1]
    assert end["text"] == "Stopped." and not end["ok"]


async def test_a_core_that_never_starts_still_gets_an_answer(phone, monkeypatch):
    monkeypatch.setattr("timmy_core.phone.link.START_WAIT_S", 0.5)
    started = []
    door, browser = await phone(core=False, start_core=lambda: started.append(1))
    await paired(door, browser)
    await asyncio.sleep(0.1)
    assert not started                       # looking doesn't start him, asking does
    end = (await hear(browser, lambda e: e["kind"] == "answer", lambda: browser.post("/ask", json={"text": "hi"})))[-1]
    assert started == [1] and not end["ok"] and "didn't start" in end["text"]


async def test_a_removed_phone_is_out_at_once(phone):
    door, browser = await phone()
    await paired(door, browser)

    async def remove():
        door.devices.remove(door.devices.all()[0]["id"])
        door.link.tell("token", text="a secret")

    heard = await hear(browser, lambda e: e["kind"] == "out", remove)
    assert not any("secret" in json.dumps(e) for e in heard)
    assert (await browser.get("/state")).status_code == 401
    assert (await browser.post("/ask", json={"text": "hi"})).status_code == 401


async def test_unpairing_from_the_phone(phone):
    door, browser = await phone()
    await paired(door, browser)
    assert (await browser.post("/leave", json={})).status_code == 200
    assert door.devices.all() == [] and (await browser.get("/state")).status_code == 401


async def test_a_phone_finds_the_core_again_after_a_restart(phone, make_server, sock_path, monkeypatch):  # noqa: F811
    """The core comes and goes all day (it closes when idle). A phone that stays open still has to get its cards."""
    monkeypatch.setattr("timmy_core.phone.link.LOOK_EVERY_S", 0.05)

    async def script(session, text, kw):
        session.results.append(await session.broker.ask(confirm_request(), 5))
        return await echo(session, text, kw)

    first, _ = await make_server(script)
    door, browser = await phone(core=False)
    await paired(door, browser)

    async def restart_and_ask():
        while not door.link.connected:
            await asyncio.sleep(0.02)
        await first.shutdown("idle")
        while door.link.connected:
            await asyncio.sleep(0.02)
        second, _ = await make_server(script)
        from timmy_core.ipc.client import CoreClient
        mac = CoreClient(sock_path)
        await mac.connect()
        running.append((mac, asyncio.create_task(mac.call("handle", timeout=None, text="from the Mac"))))

    running = []
    heard = await hear(browser, lambda e: e["kind"] == "ask", restart_and_ask)
    assert (await browser.post("/confirm", json={"confirm_id": heard[-1]["confirm_id"], "allow": True})).status_code == 200
    mac, task = running[0]
    assert (await task)["text"] == "echo: from the Mac"
    await mac.close()


# ---- attacks

async def test_another_website_cannot_use_your_phone(phone):
    door, browser = await phone()
    await paired(door, browser)
    ours = browser.headers["origin"]
    for origin in ("https://evil.example", "null", "", ours + ".evil.example", ours.replace("http:", "https:"), f"https://{NAME}"):
        r = await browser.post("/ask", json={"text": "hi"}, headers={"Origin": origin})
        assert r.status_code == 403, origin
    for kind in ("text/plain", "application/x-www-form-urlencoded", ""):
        r = await browser.post("/ask", content='{"text": "hi"}', headers={"Content-Type": kind})
        assert r.status_code == 415, kind
    r = await browser.options("/ask", headers={"Access-Control-Request-Method": "POST"})
    assert r.status_code == 405 and "access-control-allow-origin" not in r.headers
    assert (await browser.get("/ask")).status_code == 405
    assert door.link.said == type(door.link.said)([], maxlen=door.link.said.maxlen)


async def test_a_name_that_is_not_this_macs_is_refused(phone):
    door, browser = await phone()
    await paired(door, browser)
    for host in ("evil.example", "evil.example:80", "127.0.0.1.evil.example", NAME + ".evil.example", "[::1]", ""):
        for path in ("/", "/state"):
            r = await browser.get(path, headers={"Host": host, "X-Forwarded-Proto": "https"})
            assert r.status_code in (400, 421), host
    # a proxy that hides which name was used is not this Mac's own browser
    assert (await browser.get("/", headers={"X-Forwarded-For": "8.8.8.8"})).status_code == 421


async def test_through_tailscale_it_must_be_encrypted_and_the_cookie_is_locked_down(phone):
    door, browser = await phone()
    code = door.devices.new_code()
    plain = {**FROM_TAILSCALE, "X-Forwarded-Proto": "http", "Origin": f"http://{NAME}"}
    assert (await browser.post("/pair", json={"code": code, "name": "x"}, headers=plain)).status_code == 403
    r = await browser.post("/pair", json={"code": code, "name": "x"}, headers=FROM_TAILSCALE)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-timmy=")
    for part in ("httponly", "secure", "samesite=strict", "path=/"):
        assert part in cookie.lower()
    assert "domain" not in cookie.lower()
    token = cookie.split("=", 1)[1].split(";")[0]
    assert (await browser.get("/state", headers={**FROM_TAILSCALE, "Cookie": f"__Host-timmy={token}"})).status_code == 200
    assert (await browser.get("/state", headers={**FROM_TAILSCALE, "Cookie": f"timmy={token}"})).status_code == 401


async def test_guessing_codes_gets_nowhere(phone):
    door, browser = await phone()
    code = door.devices.new_code()
    seen = [(await browser.post("/pair", json={"code": "AAAA-AAAA", "name": "x"})).status_code for _ in range(12)]
    assert set(seen[:10]) == {403} and seen[10:] == [429, 429]
    door.pairings.clear()
    assert (await browser.post("/pair", json={"code": code, "name": "x"})).status_code == 403


async def test_rubbish_is_refused(phone):
    door, browser = await phone()
    await paired(door, browser)
    json_kind = {"Content-Type": "application/json"}
    for body, status in ((b"", 400), (b"[]", 400), (b"{", 400), (b"\xff\xfe", 400), (b'"hi"', 400), (b"{}", 400), (b'{"text": "  "}', 400),
                         (json.dumps({"text": "a" * 4001}).encode(), 400), (b"a" * 30_000, 413)):
        r = await browser.post("/ask", content=body, headers=json_kind)
        assert r.status_code == status, body[:20]
        assert "Traceback" not in r.text


def test_the_page_never_makes_html_out_of_words():
    from timmy_core.phone.server import HERE
    js, html = (HERE / "page.js").read_text(), (HERE / "page.html").read_text()
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "localStorage", "http://", "https://"):
        assert risky not in js, risky
    assert "style=" not in html and "onclick=" not in html and "https://" not in html


def test_only_this_mac_can_connect():
    import inspect

    from timmy_core.phone import server
    assert 'host="127.0.0.1"' in inspect.getsource(server.serve) and "proxy_headers=False" in inspect.getsource(server.serve)
