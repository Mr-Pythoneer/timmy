"""The calendar skill's calendar_events tool, against a fake bridge (no real calendar)."""
from __future__ import annotations

import datetime as dt
import importlib.util

import pytest
from test_tools_common import FakeBridge, FakeBridgeError, make_ctx

from timmy_core.skills.catalog import builtin_dir

_spec = importlib.util.spec_from_file_location("calendar_tools", builtin_dir() / "calendar" / "tools.py")
cal = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cal)

MON = dt.date(2026, 12, 21)


class CalBridge(FakeBridge):
    async def calendar_events(self, **kw):
        return self._answer("calendar_events", **kw)


@pytest.mark.parametrize("text,first,days", [
    ("today", MON, 1), ("", MON, 1), ("Tomorrow?", dt.date(2026, 12, 22), 1), ("tomorrow morning", dt.date(2026, 12, 22), 1),
    ("on Friday", dt.date(2026, 12, 25), 1), ("fri", dt.date(2026, 12, 25), 1), ("monday", MON, 1),
    ("next monday", dt.date(2026, 12, 28), 1), ("this week", MON, 7), ("next week", dt.date(2026, 12, 28), 7),
    ("this weekend", dt.date(2026, 12, 26), 2), ("next", MON, 14), ("next 3 days", MON, 3), ("this month", MON, 11),
    ("2026-12-24", dt.date(2026, 12, 24), 1), ("dec 24th", dt.date(2026, 12, 24), 1), ("24 December", dt.date(2026, 12, 24), 1),
    ("jan 5", dt.date(2027, 1, 5), 1),
])
def test_when(text, first, days):
    assert cal.parse_when(text, MON) == (first, days)


@pytest.mark.parametrize("text", ["blursday", "feb 31", "2026-13-40", "whenever", "t"])
def test_when_not_understood(text):
    assert cal.parse_when(text, MON) is None


def ev(title, h, m=0, mins=30, day=MON, **kw):
    s = dt.datetime.combine(day, dt.time(h, m))
    return {"title": title, "start": s.timestamp(), "end": (s + dt.timedelta(minutes=mins)).timestamp(), **kw}


def test_events_are_in_order_and_marked():
    now = dt.datetime(2026, 12, 21, 12, 10)
    text = cal.format_events([ev("Dentist", 15, 30, location="Main St"), ev("Standup", 9), ev("Lunch", 12, 0, 60),
                              ev("Break", 0, 0, 1440, all_day=True), ev("Gym", 18)], MON, 1, now)
    lines = text.splitlines()
    assert "Monday, December 21 (today)" in lines[0] and "12:10 PM" in lines[0] and lines[1] == "5 events:"
    assert lines[3:] == ["- all day: Break", "- 9:00 AM to 9:30 AM: Standup [over]", "- 12:00 PM to 1:00 PM: Lunch [on now]",
                         "- 3:30 PM to 4:00 PM: Dentist, at Main St [next]", "- 6:00 PM to 6:30 PM: Gym"]


def test_no_events_and_several_days():
    now = dt.datetime(2026, 12, 21, 12, 0)
    assert cal.format_events([], MON, 1, now).endswith("No events.")
    text = cal.format_events([ev("B", 9, day=MON + dt.timedelta(days=1)), ev("A", 14)], MON, 7, now)
    assert text.index("(today):") < text.index("A [next]") < text.index("(tomorrow):") < text.index(": B")


async def test_reads_one_local_day_and_marks_it_untrusted(tmp_path):
    b = CalBridge({"calendar_events": {"events": [ev("Standup", 9)], "truncated": False}})
    res = await cal.CalendarEvents().run({}, make_ctx(tmp_path, bridge=b))
    assert res.ok and res.untrusted and "Standup" in res.output
    (_, kw), = b.calls
    s, e = dt.datetime.fromtimestamp(kw["start"]), dt.datetime.fromtimestamp(kw["end"])
    assert s.time() == e.time() == dt.time() and (e.date() - s.date()).days == 1 and s.date() == dt.date.today()


async def test_problems_say_what_to_do_and_stop_workarounds(tmp_path):
    t = cal.CalendarEvents()
    b = CalBridge({"calendar_events": FakeBridgeError("permission_denied", "calendar access is denied")})
    res = await t.run({}, make_ctx(tmp_path, bridge=b))
    assert not res.ok and "Calendars" in res.output and "Don't try AppleScript" in res.output
    res = await t.run({}, make_ctx(tmp_path))
    assert not res.ok and "open Timmy.app" in res.output
    res = await t.run({"when": "blursday"}, make_ctx(tmp_path, bridge=b))
    assert not res.ok and res.data["error"] == "bad_when"


def test_preopened_for_everyday_wording():
    from timmy_core.agent.preopen import pick
    for q in ("what's on my calendar today?", "when is my next meeting", "am I free on friday", "what's my schedule tomorrow"):
        assert pick(q)[0] == "calendar", q


@pytest.mark.parametrize("q", ["what's on my calendar today?", "whats on my calendar tomorrow", "when is my next meeting?",
                               "am I free on friday?", "do I have any meetings today?", "what's my schedule today?"])
def test_calendar_questions_go_to_the_calendar_not_the_web(q):
    from timmy_core.agent.preopen import pick
    from timmy_core.router.rules import apply_rules
    hit = apply_rules(q)
    assert hit.route == "tool" and not hit.needs_browser, q
    assert pick(q)[0] == "calendar", q


def test_live_web_questions_still_go_to_the_web():
    from timmy_core.router.rules import apply_rules
    for q in ("what's the weather today?", "who won the game last night?", "will it rain on my day off tomorrow?"):
        assert apply_rules(q).needs_browser, q


def test_the_same_event_in_several_calendars_is_listed_once():
    day = [ev("Winter Holiday", 0, 0, 1440, all_day=True, calendar=c) for c in "abcd"] + [ev("Party", 0, 0, 1440, all_day=True)]
    text = cal.format_events(day + [ev("Class", 9), ev("Class", 11)], MON, 1, dt.datetime(2026, 12, 21, 8, 0))
    assert text.count("Winter Holiday") == 1 and "Party" in text and text.count("Class") == 2 and "4 events:" in text
