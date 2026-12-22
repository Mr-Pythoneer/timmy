"""The browser_* tools through the Tool interface (local test site, headless, tmp profile)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from browser_testsite import CHROMIUM_OK, Site, make_cfg

from timmy_core.tools import ALL_TOOLS, get_tool, tools_for
from timmy_core.tools.base import Tier, ToolContext

pytestmark = pytest.mark.skipif(not CHROMIUM_OK, reason="Timmy's Chromium isn't installed")

WEB_FIRST = ["browser_open", "browser_snapshot", "browser_click", "browser_type", "browser_read", "web_search"]


@pytest.fixture(scope="module")
def site():
    s = Site()
    yield s
    s.stop()


@pytest.fixture
async def ctx(tmp_path: Path):
    events: list = []
    c = ToolContext(cfg=make_cfg(tmp_path), policy=None, audit=None, workspace=tmp_path / "ws",
                    extras={"browser_profile": tmp_path / "profile",
                            "browser_on_event": lambda k, d: events.append((k, d))})
    c.extras["_events"] = events
    yield c
    s = c.extras.get("browser")
    if s is not None:
        await s.close()


async def call(ctx, name, **args):
    return await get_tool(name).run(args, ctx)


def ref_of(text: str, needle: str) -> str:
    m = re.search(r"((?:f\d+)?e\d+) " + re.escape(needle), text)
    assert m, f"{needle!r} not in:\n{text}"
    return m.group(1)


def test_registry_and_priorities():
    for n in WEB_FIRST + ["browser_press", "browser_scroll", "browser_back", "browser_tabs", "browser_wait_for",
                          "browser_screenshot", "browser_download"]:
        assert n in ALL_TOOLS and ALL_TOOLS[n].category == "web"
    picked = [t.name for t in tools_for({"web", "ui", "files", "os"})]
    assert picked[0] == "final_answer" and picked[1:7] == WEB_FIRST
    try:
        import timmy_core.tools.perception  # noqa: F401
    except Exception:
        pytest.skip("perception module not importable yet")
    assert "look" in ALL_TOOLS


async def test_open_snapshot_untrusted_and_dry_run(ctx, site):
    r = await call(ctx, "browser_open", url=site.url("/"))
    assert r.ok and r.untrusted and r.source == site.url("/")
    assert '"Home"' in r.output
    r = await call(ctx, "browser_snapshot")
    assert r.ok and r.untrusted and r.source == site.url("/") and r.data["refs_count"] >= 4
    assert 'button "Press me"' in r.output
    # dry run: describes, does nothing
    ctx.dry_run = True
    r = await call(ctx, "browser_open", url=site.url("/form"))
    assert r.ok and r.data["dry_run"] and ctx.extras["browser"].page.url == site.url("/")


async def test_click_and_type_hints_and_results(ctx, site):
    click, typ = get_tool("browser_click"), get_tool("browser_type")
    args = {"ref": "e5"}
    assert click.tier_hint(args, ctx) == Tier.CONTAINED and "_target" not in args   # no session yet
    await call(ctx, "browser_open", url=site.url("/form"))
    snap = (await call(ctx, "browser_snapshot")).output
    send = {"ref": ref_of(snap, 'button "Send it"')}
    assert click.tier_hint(send, ctx) == Tier.DANGEROUS                   # "send" → outward
    assert send["_target"] == 'button "Send it" in form "Signup"'
    assert "button \"Send it\" in form \"Signup\"" in click.plain(send)
    name = {"ref": ref_of(snap, 'textbox "Name"'), "text": "Ada"}
    assert typ.tier_hint(name, ctx) == Tier.CONTAINED and name["_target"].startswith('textbox "Name"')
    r = await typ.run(name, ctx)
    assert r.ok and "Typed 3 characters" in r.output and r.untrusted
    r = await click.run({"ref": send["ref"]}, ctx)
    assert r.ok and r.data["navigated"] and "/done" in r.data["url"]
    r = await click.run({"ref": send["ref"]}, ctx)                       # page changed: stale
    assert not r.ok and r.data["error"] == "stale_ref" and "browser_snapshot" in r.output


async def test_login_page_hands_over(ctx, site):
    r = await call(ctx, "browser_open", url=site.url("/login"))
    assert not r.ok
    assert r.output == "Paused: login on 127.0.0.1. Handed to the user."
    assert r.data["needs_user"]["kind"] == "login" and r.data["needs_user"]["url"] == site.url("/login")
    assert ("needs_user" in [k for k, _ in ctx.extras["_events"]])
    snap = (await call(ctx, "browser_snapshot")).output
    pw = {"ref": ref_of(snap, 'textbox "Password"'), "text": "anything"}
    typ = get_tool("browser_type")
    assert typ.tier_hint(pw, ctx) == Tier.DANGEROUS and pw["_field"] == "password"
    r = await typ.run(pw, ctx)
    assert not r.ok and r.data["error"] == "secret"
    secret = {"ref": ref_of(snap, 'textbox "Email"'), "text": "4111 1111 1111 1111"}
    assert typ.tier_hint(secret, ctx) == Tier.DANGEROUS
    assert not (await typ.run(secret, ctx)).ok


async def test_challenge_page_hands_over(ctx, site):
    r = await call(ctx, "browser_open", url=site.url("/challenge"))
    assert not r.ok and r.output.startswith("Paused: ") and r.data["needs_user"]["kind"] in ("bot_wall", "captcha")
    r = await call(ctx, "browser_open", url=site.url("/hcaptcha"))
    assert not r.ok and r.data["needs_user"]["kind"] == "captcha"


async def test_never_interacts_with_a_challenge(ctx, site):
    """Hard rule: even after a hand-back that didn't clear it, no click/type/press reaches a challenge page."""
    r = await call(ctx, "browser_open", url=site.url("/robotcheck"))
    assert not r.ok and r.data["needs_user"]["kind"] in ("captcha", "bot_wall")
    sess = ctx.extras["browser"]
    page = sess._active
    for tool, args in (("browser_click", {"ref": "e1"}), ("browser_type", {"ref": "e1", "text": "x"}),
                       ("browser_press", {"key": "Enter"})):
        r = await call(ctx, tool, **args)
        assert not r.ok and r.data.get("error") == "challenge" and r.data["needs_user"]
        assert r.output.startswith("Blocked:")
    assert "/verify" not in page.url


async def test_takeover_through_extras(ctx, site):
    await call(ctx, "browser_open", url=site.url("/login"))
    s = ctx.extras["browser"]
    await s.start_takeover("login on 127.0.0.1")
    r = await call(ctx, "browser_snapshot")
    assert not r.ok and r.data["error"] == "takeover_active"
    await s.end_takeover()
    assert (await call(ctx, "browser_snapshot")).ok


async def test_read_tabs_press_back_scroll_wait_screenshot(ctx, site):
    await call(ctx, "browser_open", url=site.url("/article"))
    r = await call(ctx, "browser_read")
    assert r.ok and r.untrusted and "Snails are surprisingly fast" in r.output
    r = await call(ctx, "browser_wait_for", text="moisture matters", timeout_s=3)
    assert r.ok and "showed up" in r.output
    r = await call(ctx, "browser_scroll", dy=300)
    assert r.ok and "Scrolled" in r.output
    await call(ctx, "browser_open", url=site.url("/"))
    r = await call(ctx, "browser_back")
    assert r.ok and "/article" in r.data["url"]
    r = await call(ctx, "browser_press", key="tab")
    assert r.ok and "Tab" in r.output
    r = await call(ctx, "browser_tabs")
    assert r.ok and "* 0:" in r.output
    r = await call(ctx, "browser_screenshot")
    assert r.ok and Path(r.data["path"]).exists() and not r.untrusted


async def test_dialog_note_reaches_model(ctx, site):
    await call(ctx, "browser_open", url=site.url("/dialog"))
    snap = (await call(ctx, "browser_snapshot")).output
    r = await call(ctx, "browser_click", ref=ref_of(snap, 'button "Alert me"'))
    assert r.ok and 'Note: The page showed a dialog (alert): "hello from the page"' in r.output


async def test_download_prepare_plain_and_run(ctx, site, tmp_path):
    tool = get_tool("browser_download")
    args = {"ref_or_url": site.url("/files/report.txt")}
    assert tool.tier_hint(args, ctx) == Tier.WIDE
    head = (await tool.prepare(args, ctx))["_head"]
    assert head["filename"] == "report.txt" and head["size"] == 25
    plain = tool.plain(args)
    assert '"report.txt"' in plain and "25 bytes" in plain and "127.0.0.1" in plain and "text/plain" in plain
    r = await tool.run(args, ctx)
    assert r.ok and Path(r.data["path"]) == tmp_path / "ws" / "downloads" / "report.txt"
    # without prepare the confirmation still names file and source
    assert "report.txt" in tool.plain({"ref_or_url": "https://files.example/a/report.txt"})


async def test_blocked_open(ctx, site):
    r = await call(ctx, "browser_open", url="http://192.168.0.1/")
    assert not r.ok and r.data["error"] == "blocked"
    assert not ctx.extras["browser"].is_open


async def test_prepare_gives_policy_context(ctx, site):
    click, typ, press = get_tool("browser_click"), get_tool("browser_type"), get_tool("browser_press")
    assert click.prepare({"ref": "e1"}, ctx) == {}                    # no browser yet: nothing to add
    await call(ctx, "browser_open", url=site.url("/form"))
    snap = (await call(ctx, "browser_snapshot")).output
    a = {"ref": ref_of(snap, 'button "Send it"')}
    extra = click.prepare(a, ctx)
    assert extra == {"_url": site.url("/form"), "_target": 'button "Send it" in form "Signup"'}
    name_ref = ref_of(snap, 'textbox "Name"')
    await ctx.extras["browser"].page.locator("#name").focus()
    p = {"key": "Enter"}
    extra = await press.prepare(p, ctx)
    assert extra["_url"] == site.url("/form") and extra["_target"] == 'textbox "Name" in form "Signup"'
    assert "on textbox \"Name\"" in press.plain(p)
    assert extra["_submits"] == "Send it"                             # what Enter there would really press
    assert (await typ.prepare({"ref": name_ref, "text": "x", "submit": True}, ctx))["_submits"] == "Send it"
    t = {"ref": name_ref, "text": "x"}
    assert "_field" not in await typ.prepare(t, ctx)
    await call(ctx, "browser_open", url=site.url("/login"))
    snap = (await call(ctx, "browser_snapshot")).output
    t = {"ref": ref_of(snap, 'textbox "Password"'), "text": "x"}
    extra = await typ.prepare(t, ctx)
    assert extra["_field"] == "password" and extra["_url"] == site.url("/login")
    await ctx.extras["browser"].page.locator("input[name=pw]").focus()
    assert (await press.prepare({"key": "Enter"}, ctx))["_field"] == "password"
    d = {"ref_or_url": site.url("/files/report.txt")}
    extra = await get_tool("browser_download").prepare(d, ctx)
    assert extra["_url"] == site.url("/login") and extra["_download_url"] == site.url("/files/report.txt")


async def test_a_clicked_switch_says_on_or_off(ctx, site):
    """The page keeps showing its saved "(On)" next to a switch just turned off. The model believed that and clicked again."""
    await call(ctx, "browser_open", url=site.url("/switches"))
    snap = (await call(ctx, "browser_snapshot")).output
    email, dark = ref_of(snap, 'switch "Email news"'), ref_of(snap, 'switch "Dark mode"')
    assert "It is now off (a Save button" in (await call(ctx, "browser_click", ref=email)).output
    assert "It is now on" in (await call(ctx, "browser_click", ref=email)).output
    assert "It is now on" in (await call(ctx, "browser_click", ref=dark)).output
    for other in ('radio "Weekly"', 'button "Save"'):
        assert "It is now" not in (await call(ctx, "browser_click", ref=ref_of(snap, other))).output


async def test_clicking_a_field_points_at_browser_type(ctx, site):
    await call(ctx, "browser_open", url=site.url("/form"))
    snap = (await call(ctx, "browser_snapshot")).output
    ref = re.search(r"((?:f\d+)?e\d+) textbox", snap).group(1)
    assert "fill it with browser_type" in (await call(ctx, "browser_click", ref=ref)).output
