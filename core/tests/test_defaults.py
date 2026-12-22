"""Default apps (Settings → Default apps), "tell Claude …", and Ledger as the calendar. Nothing real is opened."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest
from test_calendar import CalBridge, cal
from test_session import Cfg, make
from test_tools_common import FakeBridgeError, make_ctx

from timmy_core.agent.focus import Focus
from timmy_core.agent.preopen import LEDGER_ASKS, pick
from timmy_core.defaults import Defaults, for_claude, link_ok
from timmy_core.router.rules import apply_rules
from timmy_core.safety.policy import Action, Policy, Proposal
from timmy_core.tools import claude as claude_mod
from timmy_core.tools import system
from timmy_core.tools.base import Tier


def save(home, **kw):
    home.mkdir(parents=True, exist_ok=True)
    (home / "defaults.json").write_text(json.dumps(kw), "utf-8")
    return Defaults.load(home)


@pytest.fixture
def opened(monkeypatch):
    """Every `open` command that would have run."""
    calls = []

    async def run(argv, **kw):
        calls.append(argv)
        return {"exit_code": 0, "timed_out": False, "output": ""}
    monkeypatch.setattr(system, "_run", run)
    monkeypatch.setattr(claude_mod, "_run", run)
    return calls


# ---------- the file ----------

def test_no_file_or_a_broken_one_means_the_macs_own_apps(tmp_path):
    assert Defaults.load(tmp_path) == Defaults()
    for bad in ("{", "[]", "null", '{"names": 3, "links": ["x"], "calendar": 7, "notes": {"a": 1}}'):
        (tmp_path / "defaults.json").write_text(bad)
        assert Defaults.load(tmp_path) == Defaults(), bad


def test_only_safe_targets_are_kept(tmp_path):
    d = save(tmp_path, links="Zen.app", notes="-a evil", music="Spotify", email="Mail", claude="code",
             names={"Homework Site": "https://example.com/hw", "bad": "file:///etc/passwd", "bad2": "javascript:alert(1)",
                    "bad3": "https://", "x": "Steam", "my game": "Steam", "playlist": "spotify:playlist:1", "bad4": "../../x"})
    assert (d.links, d.apps, d.claude) == ("Zen", {"music": "Spotify"}, "code")
    assert d.names == {"homework site": "https://example.com/hw", "my game": "Steam", "playlist": "spotify:playlist:1"}
    assert link_ok("ledger://open") and not link_ok("http:x") and not link_ok("DATA:text/html,x")


@pytest.mark.parametrize("name,request_,want", [
    ("calendar", "open my calendar", "Ledger"), ("Calendar", "open calendar", "Ledger"),
    ("Calendar", "open apple calendar", "Calendar"), ("Apple Calendar", "", "Calendar"),
    ("notes", "open my notes", "Trilium Notes"), ("Notes", "open Apple Notes", "Notes"), ("Apple Notes", "", "Notes"),
    ("my homework site", "", "https://example.com"), ("Safari", "open Safari", "Safari"), ("mail", "", "mail"),
])
def test_resolve(tmp_path, name, request_, want):
    d = save(tmp_path, calendar="ledger", notes="Trilium Notes", names={"homework site": "https://example.com"})
    assert d.resolve(name, request_) == want


def test_the_prompt_only_mentions_what_the_request_is_about(tmp_path):
    d = save(tmp_path, notes="Trilium Notes", music="Spotify", names={"homework site": "https://example.com"})
    assert d.prompt_line("what's my battery at") == ""
    assert "Trilium" in d.prompt_line("make a note about snails") and "Spotify" not in d.prompt_line("make a note about snails")
    assert "https://example.com" in d.prompt_line("read the homework site and sum it up")
    assert d.prompt_line("make a note in Apple Notes") == ""
    assert d.swaps("my notes about snails") == {"apple-notes": "Trilium Notes"}


def test_the_agent_cannot_change_its_own_defaults(tmp_path):
    ctx = make_ctx(tmp_path)
    p = Policy(ctx.cfg, workspace=ctx.workspace)
    for tool, args in (("fs_write", {"path": "~/.timmy/defaults.json", "content": "{}"}),
                       ("run_shell", {"command": "echo '{}' > ~/.timmy/defaults.json"})):
        assert p.decide(Proposal(tool=tool, args=args, tier_hint=Tier.CONTAINED)).action == Action.BLOCK, tool


# ---------- "tell Claude …" ----------

@pytest.mark.parametrize("q,want", [
    ("tell claude to fix the login bug", ("Fix the login bug", None)),
    ("Tell Claude that I'm done with step 2", ("I'm done with step 2", None)),
    ("hey timmy, can you ask claude what the fastest sorting algorithm is", ("What the fastest sorting algorithm is", None)),
    ("tell claude code to run the tests", ("Run the tests", "code")),
    ("ask Claude: why is the sky blue?", ("Why is the sky blue?", None)),
    ("tell claude\nline one\nline two", ("Line one\nline two", None)),
    # these need something looked up first
    ("tell claude what's on my calendar tomorrow", None), ("tell claude about this page", None), ("tell claude that", None),
    ("tell claude to summarize this page", None),
    ("ask claude to sum up my emails", None), ("tell claude what you found", None), ("ask claude to read ~/notes/a.txt", None),
    # not a message to Claude
    ("what is claude", None), ("open claude", None), ("tell me about claude", None), ("tell claudette i'm late", None),
])
def test_for_claude(q, want):
    assert for_claude(q) == want


def test_claude_requests_never_go_to_messages_or_chat():
    for q in ("tell claude i'm late", "ask claude what's on my calendar", "message claude that the build broke"):
        assert "claude" in pick(q) and "messages" not in pick(q), q
        assert apply_rules(q).route == "tool", q
    assert pick("tell mom i'm late") == ["messages"]
    assert "claude" in pick("send my notes about snails to claude")
    assert "claude" not in pick("open claude.ai in the browser") + pick("tell mom claude is cool")


def test_a_list_in_a_file_is_not_in_reminders():
    assert "reminders" not in pick("What's the third item on my todo list (todo.txt)?")
    assert "reminders" in pick("what's on my todo list") and "reminders" in pick("remind me to call Sam at 5")


async def test_tell_claude_fills_in_the_message_and_never_opens_the_web(tmp_path, opened):
    ctx = make_ctx(tmp_path)
    r = await claude_mod.TellClaude().run({"text": "Fix this & that? #1 – ü\n2nd"}, ctx)
    assert r.ok and "Press Return" in r.output
    assert opened == [["/usr/bin/open", "claude://claude.ai/new?q=Fix%20this%20%26%20that%3F%20%231%20%E2%80%93%20%C3%BC%0A2nd"]]
    r = await claude_mod.TellClaude().run({"text": "x", "where": "code"}, ctx)
    assert opened[-1][1] == "claude://code/new?q=x"
    assert not (await claude_mod.TellClaude().run({"text": "x" * 15000}, ctx)).ok and len(opened) == 2


def test_policy_for_tell_claude(tmp_path):
    ctx = make_ctx(tmp_path)
    p = Policy(ctx.cfg, workspace=ctx.workspace)
    ask = dict(tool="tell_claude", args={"text": "hi"}, tier_hint=Tier.CONTAINED)
    assert p.decide(Proposal(**ask)).action == Action.ALLOW
    assert p.decide(Proposal(**ask, after_untrusted=True, untrusted_source="web:x", steered=True)).action == Action.ASK


# ---------- without a model ----------

def session(tmp_path):
    s, events, mgr = make(tmp_path)
    ctx = make_ctx(tmp_path)
    s.cfg.home = ctx.cfg.home
    s._policy, s._tool_ctx = Policy(ctx.cfg, workspace=ctx.workspace), lambda bridge: ctx
    return s, events, mgr

async def test_tell_claude_needs_no_model(tmp_path, opened):
    s, events, mgr = session(tmp_path)
    r = await s.handle("tell claude to fix the tests")
    assert opened == [["/usr/bin/open", "claude://claude.ai/new?q=Fix%20the%20tests"]]
    assert "Press Return" in r.text and mgr.ensured == []
    assert [e.kind for e in events] == ["tool_call", "tool_result", "route", "final"]


async def test_open_a_name_from_settings_needs_no_model(tmp_path, opened):
    s, _, mgr = session(tmp_path)
    save(s.cfg.home, calendar="ledger", names={"homework site": "https://example.com"})
    await s.handle("open my homework site")
    await s.handle("open my calendar")
    assert opened == [["/usr/bin/open", "https://example.com"], ["/usr/bin/open", "-a", "Ledger"]]
    assert mgr.ensured == []


async def test_links_open_in_the_chosen_browser(tmp_path, opened, monkeypatch):
    ctx = make_ctx(tmp_path)
    save(ctx.cfg.home, links="Zen")
    await system.OpenUrl().run({"url": "https://example.com"}, ctx)
    assert opened == [["/usr/bin/open", "-a", "Zen", "https://example.com"]]


def test_an_app_opened_for_the_user_stays(tmp_path):
    f = Focus(None, front_fn=lambda: None)
    f.begin("tell claude hi")
    assert not f.wants("Claude")
    f.keep("Claude")
    assert f.wants("Claude")
    f.begin("next")
    assert not f.wants("Claude")


# ---------- Ledger ----------

NOW = dt.datetime.now().replace(microsecond=0)
DAY = dt.datetime.combine(NOW.date(), dt.time())


def z(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def feed():
    return "\r\n".join([
        "BEGIN:VCALENDAR", "X-WR-CALNAME:Ledger",
        "BEGIN:VEVENT", "UID:class-1@ledger.local", f"DTSTART:{z(DAY.replace(hour=9))}", f"DTEND:{z(DAY.replace(hour=10))}",
        "SUMMARY:Science\\, Gr", " ade 8", "LOCATION:Room 2", "URL;VALUE=URI:ledger://class/1", "END:VEVENT",
        "BEGIN:VEVENT", "UID:task-1@ledger.local", f"DTSTART:{z(DAY.replace(hour=23, minute=59))}", "SUMMARY:◆ Lab report",
        "END:VEVENT",
        "BEGIN:VEVENT", "SUMMARY:broken", "END:VEVENT",
        "BEGIN:VEVENT", "UID:task-2@ledger.local", f"DTSTART:{z(DAY + dt.timedelta(days=1, hours=12))}", "SUMMARY:◆ Essay",
        "END:VEVENT", "END:VCALENDAR", ""])


def apple(title, hour, cal_id="A", **kw):
    t = DAY.replace(hour=hour).timestamp()
    return {"title": title, "start": t, "end": t + 1800, "all_day": False, "location": "", "calendar": "Home",
            "calendar_id": cal_id, "uid": title, "writable": True, **kw}


def test_parse_feed():
    f = cal.parse_feed(feed())
    assert [(e["title"], e["due"]) for e in f] == [("Science, Grade 8", False), ("Lab report", True), ("Essay", True)]
    assert f[0]["location"] == "Room 2" and cal.parse_feed("BEGIN:VCALENDAR") == []


async def ask(tmp_path, monkeypatch, bridge, text=None, chosen=None, when="today"):
    ctx = make_ctx(tmp_path, bridge=bridge)
    save(ctx.cfg.home, calendar="ledger")
    monkeypatch.setattr(cal, "_get_feed", lambda: text)
    monkeypatch.setattr(cal, "ledger_calendars", lambda: chosen)
    return await cal.CalendarEvents().run({"when": when}, ctx)


async def test_ledger_is_its_classes_homework_and_chosen_calendars(tmp_path, monkeypatch):
    b = CalBridge({"calendar_events": {"events": [
        apple("Dentist", 15), apple("Work party", 18, "B"), apple("Bank Holiday", 0, "C", writable=False),
        apple("Science, Grade 8", 9, "L", uid="class-1@ledger.local", calendar="Ledger")], "truncated": False}})
    r = await ask(tmp_path, monkeypatch, b, feed(), {"A"})
    assert r.ok and r.untrusted and r.output.startswith("Ledger, the user's calendar")
    assert r.output.count("Science, Grade 8") == 1 and "Dentist" in r.output and "Essay" not in r.output
    assert "- due 11:59 PM: Lab report (assignment, not handed in" in r.output
    assert "not shown in Ledger: Work party" in r.output and "Bank Holiday" not in r.output


async def test_ledger_off_says_so_and_falls_back(tmp_path, monkeypatch):
    b = CalBridge({"calendar_events": {"events": [apple("Dentist", 15)], "truncated": False}})
    r = await ask(tmp_path, monkeypatch, b, None)
    assert r.ok and "Dentist" in r.output and "Ledger didn't answer" in r.output


async def test_ledger_works_without_calendar_permission(tmp_path, monkeypatch):
    b = CalBridge({"calendar_events": FakeBridgeError("permission_denied", "calendar access is denied")})
    r = await ask(tmp_path, monkeypatch, b, feed())
    assert r.ok and "Lab report" in r.output and "other events are missing" in r.output


async def test_far_ahead_says_the_feed_ends(tmp_path, monkeypatch):
    b = CalBridge({"calendar_events": {"events": [], "truncated": False}})
    r = await ask(tmp_path, monkeypatch, b, feed(), when=(NOW.date() + dt.timedelta(days=40)).isoformat())
    assert "only three weeks ahead" in r.output


async def test_without_the_setting_ledger_is_never_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(cal, "_get_feed", lambda: pytest.fail("asked Ledger"))
    b = CalBridge({"calendar_events": {"events": [apple("Dentist", 15)], "truncated": False}})
    r = await cal.CalendarEvents().run({"when": "today"}, make_ctx(tmp_path, bridge=b))
    assert r.ok and "Dentist" in r.output and "Ledger" not in r.output


def test_ledger_calendars(tmp_path):
    db = tmp_path / "l.sqlite"
    assert cal.ledger_calendars(db) is None
    c = sqlite3.connect(db)
    c.execute("create table kv (key text primary key, value text)")
    c.commit()
    assert cal.ledger_calendars(db) is None
    c.execute("insert into kv values ('appleCalendars', 'A,B')")
    c.commit()
    c.close()
    assert cal.ledger_calendars(db) == {"A", "B"}


@pytest.mark.parametrize("q", ["what homework do i have for tomorrow", "what's due tomorrow?", "do i have any homework",
                               "what assignments are due this week", "when is my next class", "which class do i have now"])
def test_homework_questions_reach_the_calendar(q):
    assert apply_rules(q).route == "tool" and not apply_rules(q).needs_browser, q
    assert LEDGER_ASKS.search(q), q
