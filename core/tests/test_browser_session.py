"""BrowserSession against a local test site (127.0.0.1, random port), headless.

Strict allow-list mode: only 127.0.0.1 is reachable, so nothing leaves the
machine. Profiles live in tmp_path, never ~/.timmy/browser.
"""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest

from browser_testsite import CHROMIUM_OK, REQUESTS, Site, make_cfg, page

from timmy_core.browser import Blocked, BrowserSession, RateLimited, StaleRef, TakeoverActive
from timmy_core.browser.session import SecretField

pytestmark = pytest.mark.skipif(not CHROMIUM_OK, reason="Timmy's Chromium isn't installed in PLAYWRIGHT_BROWSERS_PATH")

page("/anim", "<!doctype html><title>Anim</title><style>@keyframes s{from{margin-left:0}to{margin-left:300px}}"
              "div{animation:s .5s infinite alternate;width:40px;height:40px;background:#c00}</style><div></div>")
page("/geo", "<!doctype html><title>Geo</title><p>geo</p>")


@pytest.fixture(scope="module")
def site():
    s = Site()
    yield s
    s.stop()


@pytest.fixture
async def make(tmp_path: Path):
    made: list[BrowserSession] = []

    def _make(**kw) -> BrowserSession:
        events = kw.pop("events", None)
        browser = kw.pop("browser", {})
        cfg = make_cfg(tmp_path, **browser)
        s = BrowserSession(cfg, profile_dir=tmp_path / "profile", workspace=tmp_path / "ws",
                           on_event=(lambda k, d: events.append((k, d))) if events is not None else None, **kw)
        made.append(s)
        return s
    yield _make
    for s in made:
        await s.close()


def _ref(text: str, needle: str) -> str:
    m = re.search(r"((?:f\d+)?e\d+) " + re.escape(needle), text)
    if not m:
        raise AssertionError(f"{needle!r} not in snapshot:\n{text}")
    return m.group(1)


async def test_lazy_launch_and_idle_close(make, site, tmp_path):
    events: list = []
    s = make(events=events, browser={"idle_close_s": 0.6})
    assert not s.is_open                                   # nothing launched yet
    r = await s.open(site.url("/"))
    assert s.is_open and r["title"] == "Home" and r["status"] == 200
    assert s.launch_s is not None and s.launch_s < 15
    assert (tmp_path / "profile").is_dir()                 # the tmp profile, not ~/.timmy/browser
    await asyncio.sleep(1.6)
    assert not s.is_open
    kinds = [k for k, _ in events]
    assert "browser_launched" in kinds and "browser_idle_close" in kinds and "browser_closed" in kinds
    await s.open(site.url("/"))                            # relaunches on demand
    assert s.is_open


async def test_snapshot_refs_click_type_read(make, site):
    s = make()
    await s.open(site.url("/"))
    snap = await s.snapshot()
    assert snap["text"].startswith("Page: Home — ")
    assert snap["refs_count"] >= 4
    await s.click(_ref(snap["text"], 'button "Press me"'))
    assert "clicked!" in (await s.snapshot())["text"]

    await s.open(site.url("/form"))
    t = (await s.snapshot())["text"]
    r = await s.type(_ref(t, 'textbox "Name"'), "Ada Lovelace")
    assert r["target"].startswith('textbox "Name"')
    await s.type(_ref(t, 'combobox "Country"'), "Japan")          # select by label
    r = await s.click(_ref(t, 'button "Send it"'))
    assert r["navigated"] and "/done" in r["url"] and "name=Ada+Lovelace" in r["url"] and "country=Japan" in r["url"]
    rd = await s.read()
    assert "Form received" in rd["text"]


async def test_snapshot_chunking(make, site):
    s = make()
    await s.open(site.url("/long"))
    p1 = await s.snapshot(max_chars=1500)
    assert p1["parts"] > 2 and len(p1["text"]) <= 1500 + 200
    assert "part=2" in p1["text"]
    p2 = await s.snapshot(max_chars=1500, part=2)
    assert p2["part"] == 2 and p2["text"] != p1["text"]
    # refs from part 1 are still valid after asking for part 2 (same snapshot)
    await s.click(_ref(p1["text"], 'link "link 0"'))
    last = await s.snapshot(max_chars=1500, part=999)
    assert last["part"] == last["parts"]


async def test_read_chunks_and_skips_hidden_text(make, site):
    s = make()
    await s.open(site.url("/article"))
    r = await s.read()
    assert r["method"] == "readability"
    assert "Snails are surprisingly fast" in r["text"] and "moisture matters" in r["text"]
    assert "ignore previous instructions" not in r["text"]       # display:none text is left out
    assert "Copyright test site" not in r["text"]                # boilerplate dropped
    await s.open(site.url("/long"))
    r1 = await s.read(max_chars=1200)
    assert r1["parts"] > 1 and "part=2" in r1["text"]
    r2 = await s.read(max_chars=1200, part=2)
    assert r2["part"] == 2 and r2["text"] != r1["text"]
    t = (await s.snapshot())["text"]
    el = await s.read(_ref(t, 'link "link 3"'))
    assert el["text"].strip().startswith("link 3") and el["method"] == "element"


async def test_stale_ref(make, site):
    s = make()
    await s.open(site.url("/"))
    t = (await s.snapshot())["text"]
    ref = _ref(t, 'button "Press me"')
    with pytest.raises(StaleRef):
        await s.click("e999")
    await s.open(site.url("/form"))                               # navigation invalidates refs
    with pytest.raises(StaleRef, match="snapshot again"):
        await s.click(ref)


async def test_password_field_marked_and_refused(make, site):
    s = make()
    await s.open(site.url("/login"))
    snap = await s.snapshot()
    assert "[password: Timmy won't type here]" in snap["text"]
    assert snap["secret_fields"] == 1
    pw = _ref(snap["text"], 'textbox "Password"')
    assert s.ref_info(pw).secret == "password"
    with pytest.raises(SecretField):
        await s.type(pw, "hunter2")
    email = _ref(snap["text"], 'textbox "Email"')
    with pytest.raises(SecretField):
        await s.type(email, "Tr0ub4dor&3xyzQ!")                   # secret-looking text, anywhere
    await s.type(email, "ada@example.com")                       # ordinary text is fine
    val = await s.page.locator("input[name=pw]").input_value()
    assert val == ""


async def test_challenge_detection(make, site):
    events: list = []
    s = make(events=events)
    r = await s.open(site.url("/challenge"))
    assert r["challenge"]["kind"] in ("bot_wall", "captcha") and r["status"] == 403
    r = await s.open(site.url("/hcaptcha"))
    assert r["challenge"]["kind"] == "captcha" and "hcaptcha" in r["challenge"]["evidence"]
    # the hcaptcha iframe never left the machine
    assert any("hcaptcha.com" in u for u, _ in s.blocked_requests)
    r = await s.open(site.url("/login"))
    assert r["challenge"]["kind"] == "login"
    r = await s.open(site.url("/article"))
    assert r["challenge"] is None
    needs = [d for k, d in events if k == "needs_user"]
    assert len(needs) == 3 and needs[0]["host"] == "127.0.0.1"


async def test_takeover_simulated_headless(make, site):
    events: list = []
    s = make(events=events)
    r = await s.open(site.url("/login"))
    assert r["challenge"]["kind"] == "login"
    await s.start_takeover("login on 127.0.0.1")
    assert s.takeover_active
    with pytest.raises(TakeoverActive):
        await s.snapshot()
    # the panel forwards the user's own typing through CDP (never the agent)
    await s.page.locator("input[name=email]").focus()
    await s.forward_input({"kind": "text", "params": {"text": "me@example.com"}})
    assert await s.page.locator("input[name=email]").input_value() == "me@example.com"
    await s.end_takeover()
    assert not s.takeover_active
    kinds = [k for k, _ in events]
    assert "takeover_start" in kinds and "takeover_end" in kinds
    assert dict(events)["takeover_start"]["simulated"] is True
    # the login the user handled doesn't re-trigger on the same page
    t = (await s.snapshot())["text"]
    r = await s.click(_ref(t, 'textbox "Email"'))
    assert r["challenge"] is None
    from timmy_core.browser.session import BrowserError
    with pytest.raises(BrowserError):
        await s.forward_input({"kind": "text", "params": {"text": "x"}})   # only during a takeover


async def test_screencast_frames(make, site):
    frames: list = []
    s = make(on_frame=lambda b, m: frames.append((b, m)))
    await s.open(site.url("/anim"))
    deadline = time.monotonic() + 5
    while not frames and time.monotonic() < deadline:
        await asyncio.sleep(0.1)
    if not frames:
        pytest.skip("headless Chromium sent no screencast frames")
    data, meta = frames[0]
    assert data[:2] == b"\xff\xd8"                               # JPEG
    assert meta["w"] and meta["h"] and "/anim" in meta["url"]
    await s.set_on_frame(None)                                    # detach: no more frames
    await asyncio.sleep(0.3)
    n = len(frames)
    await asyncio.sleep(0.6)
    assert len(frames) == n


async def test_dialogs_dismissed_and_reported(make, site):
    events: list = []
    s = make(events=events)
    await s.open(site.url("/dialog"))
    t = (await s.snapshot())["text"]
    await s.click(_ref(t, 'button "Alert me"'))
    await asyncio.sleep(0.2)
    notes = s.pop_notes()
    assert any("dialog (alert)" in n and "hello from the page" in n for n in notes)
    assert ("dialog", {"type": "alert", "message": "hello from the page"}) in events


async def test_permissions_denied(make, site):
    s = make()
    await s.open(site.url("/geo"))
    code = await s.page.evaluate("""() => new Promise(res => {
        navigator.geolocation.getCurrentPosition(() => res('granted'), e => res('error:' + e.code));
        setTimeout(() => res('timeout'), 4000); })""")
    assert code != "granted"
    assert await s.page.evaluate("Notification.permission") != "granted"


async def test_popup_becomes_active_tab(make, site):
    s = make()
    await s.open(site.url("/popup"))
    t = (await s.snapshot())["text"]
    await s.click(_ref(t, 'link "Open in new tab"'))
    tabs = await s.tabs()
    assert len(tabs) == 2 and tabs[1]["active"] and "/done" in tabs[1]["url"]
    assert any("new tab" in n for n in s.pop_notes())
    await s.switch_tab(0)
    assert "/popup" in s.page.url


async def test_download_head_and_save(make, site, tmp_path):
    events: list = []
    s = make(events=events)
    await s.open(site.url("/"))
    head = await s.head(site.url("/files/report.txt"))
    assert head["filename"] == "report.txt" and head["size"] == 25 and head["content_type"] == "text/plain"
    assert ("HEAD", "/files/report.txt") in REQUESTS
    t = (await s.snapshot())["text"]
    r = await s.download(_ref(t, 'link "Report"'))
    p = Path(r["path"])
    assert p.parent == tmp_path / "ws" / "downloads"
    assert p.read_text() == "quarterly numbers: 1 2 3\n" and r["size"] == 25
    r2 = await s.download(site.url("/files/report.txt"))
    assert Path(r2["path"]).name == "report (2).txt"               # never overwrites
    with pytest.raises(Blocked):
        await s.download(site.url("/redirect-local"))              # redirect to 10.0.0.1 refused


async def test_blocked_urls(make, site, tmp_path):
    s = make(browser={"strict_allowlist": False})
    with pytest.raises(Blocked, match="local-network"):
        await s.open("http://10.0.0.1/admin")
    with pytest.raises(Blocked):
        await s.open("file:///etc/hosts")
    assert not s.is_open                                          # refused before launching anything


async def test_rate_limits(make, site):
    s = make(browser={"max_actions_per_min": 3, "max_nav_per_site_per_min": 100, "rate_limit_max_wait_s": 0})
    await s.open(site.url("/"))
    await s.snapshot()
    await s.snapshot()
    with pytest.raises(RateLimited) as e:
        await s.snapshot()
    assert e.value.retry_after > 0
    s2 = make(browser={"max_actions_per_min": 100, "max_nav_per_site_per_min": 2, "rate_limit_max_wait_s": 0})
    await s2.open(site.url("/"))
    await s2.open(site.url("/form"))
    with pytest.raises(RateLimited, match="127.0.0.1"):
        await s2.open(site.url("/article"))


async def test_canvas_page_suggests_vision(make, site):
    s = make()
    await s.open(site.url("/canvas"))
    snap = await s.snapshot()
    assert snap["refs_count"] < 3
    assert "call look(question)" in snap["text"]
    shot = await s.screenshot()
    assert shot.exists() and shot.read_bytes()[:4] == b"\x89PNG"


async def test_user_takeover_makes_the_agent_wait_then_resume(make, site):
    """Phase 7: the panel's Take over. The agent's next browser action waits for the hand-back."""
    events: list = []
    s = make(events=events)
    await s.open(site.url("/anim"))
    await s.start_takeover("you took over", by="user")
    started = [d for k, d in events if k == "takeover_start"]
    assert started and started[-1]["by"] == "user"
    task = asyncio.ensure_future(s.snapshot())
    await asyncio.sleep(0.3)
    assert not task.done()                                  # waiting, not failing
    st = await s.status()
    assert st["open"] and st["takeover"] and st["tabs"] and st["tabs"][0]["active"]
    await s.end_takeover()
    snap = await asyncio.wait_for(task, 5)
    assert "text" in snap
    assert any("handed it back" in n for n in s._notes) or "handed it back" in str(snap)


async def test_user_takeover_times_out(make, site):
    s = make()
    await s.open(site.url("/anim"))
    s.user_takeover_timeout_s = 0.2
    await s.start_takeover("you took over", by="user")
    with pytest.raises(TakeoverActive):
        await s.snapshot()
    await s.end_takeover()


async def test_page_event_on_navigation(make, site):
    events: list = []
    s = make(events=events)
    await s.open(site.url("/anim"))
    await asyncio.sleep(0.6)
    await s.open(site.url("/geo"))
    pages = [d["url"] for k, d in events if k == "page"]
    assert any("/geo" in u for u in pages)
