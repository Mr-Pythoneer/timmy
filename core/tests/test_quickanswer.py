"""Everyday questions answered by code (quickanswer.py): what counts as one, and what is said."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from test_calendar import CalBridge, cal, ev
from test_session import FakeAgent, make
from test_tools_common import make_ctx

from timmy_core import quickanswer as q
from timmy_core.agent.preopen import pick
from timmy_core.agent.prompt import is_multi_step
from timmy_core.models.backend import sse_lines

TUE = dt.date(2026, 12, 22)
NOW = dt.datetime(2026, 12, 22, 17, 2)


@pytest.mark.parametrize("text,kind,day", [
    ("What do I have next?", "next", ""), ("What event do I have next?", "next", ""), ("hey timmy, what's next", "next", ""), ("What’s coming up?", "next", ""),
    ("when is my next event", "next", ""), ("What's on my calendar today?", "day", "today"), ("whats on tomorrow", "day", "tomorrow"),
    ("Do I have anything on Friday?", "day", "friday"), ("what do I have tonight", "day", "tonight"), ("what's on my calendar", "day", "today"),
    ("can you tell me what I have tomorrow please", "day", "tomorrow"), ("what's due tomorrow?", "due", "tomorrow"), ("what homework do I have", "due", ""),
    ("do I have any homework due today", "due", "today"), ("what time is it?", "time", ""), ("What's today's date?", "date", ""),
    ("what class do I have next?", "class", ""), ("When's my next class", "class", ""), ("what classes do I have tomorrow", "classes", "tomorrow"),
    ("What's my battery at?", "battery", ""), ("how much battery do I have left", "battery", ""), ("Turn the volume down", "volume", ""),
    ("turn up the volume a bit", "volume", ""), ("set the volume to 30%", "volume", ""), ("what's the volume at", "volume", "")])
def test_understood(text, kind, day):
    a = q.understand(text, homework=True)
    assert a and (a.kind, a.day) == (kind, day)


@pytest.mark.parametrize("text", [
    "What do I have next to the printer?", "what's next on the roadmap for macOS", "What's on TV tonight?", "what time is it in Tokyo", "what time is my exam",
    "what's on my calendar today and email it to mom", "Move what I have next to 5", "what day is it on friday", "set the volume to 300", "turn it down",
    "what's the battery life of an iPhone", "What do I have next week?", "what's happening in the world today", "add a meeting tomorrow", "", "tell me what's new",
    "what class should I take next", "do I have anything in my downloads folder", "volume of a sphere", "what's due diligence"])
def test_left_to_the_model(text):
    assert q.understand(text, homework=True) is None


def test_homework_needs_a_calendar_that_knows_it():
    assert q.understand("what's due tomorrow?") is None and q.understand("what do I have tomorrow?")


def events(*es, first=TUE):
    return cal.plain_events(list(es), first)


def test_next():
    robotics = ev("First robotics", 17, 30, 150, day=TUE)
    holiday = ev("Solstice", 0, 0, 1440, day=TUE, all_day=True)
    assert q.say_next(events(holiday, robotics), NOW) == "Next: First robotics at 5:30 PM, in 28 minutes."
    on = ev("Lab", 16, 0, 90, day=TUE, location="Room 104")
    assert q.say_next(events(on, robotics), NOW) == "Lab is on now, until 5:30 PM. After that: First robotics at 5:30 PM, in 28 minutes."
    maths = ev("Maths", 9, 20, day=TUE + dt.timedelta(days=1), location="Room 104")
    essay = {**ev("Essay", 21, 0, 0, day=TUE), "due": True}
    assert q.say_next(events(maths, essay), NOW) == "Next: Maths tomorrow at 9:20 AM, in Room 104. Due today at 9 PM: Essay."
    assert q.say_next([], NOW) == "Nothing on your calendar for the next two weeks."


def test_a_day():
    es = events(ev("Maths", 9, 20, day=TUE), ev("First robotics", 17, 30, 150, day=TUE), ev("Solstice", 0, 0, 1440, day=TUE, all_day=True))
    assert q.say_day(es, NOW, TUE, "today") == "Still to come today: First robotics at 5:30 PM. All day: Solstice."
    assert q.say_day(es, dt.datetime(2026, 12, 22, 23), TUE, "today").startswith("Nothing else on your calendar today.")
    wed = TUE + dt.timedelta(days=1)
    es = events(*[ev(n, h, day=wed) for n, h in (("A", 9), ("B", 10), ("C", 11))], first=wed)
    assert q.say_day(es, NOW, wed, "tomorrow") == "You have tomorrow: A at 9 AM, B at 10 AM, and C at 11 AM."
    assert q.say_day([], NOW, wed, "tomorrow") == "Nothing on your calendar tomorrow."
    assert "Lunch" not in q.say_day(events(ev("Lunch", 12, day=TUE), ev("Film", 20, day=TUE)), dt.datetime(2026, 12, 22, 10), TUE, "tonight")


def test_whats_due():
    essay = {**ev("Essay", 21, 0, 0, day=TUE), "due": True}
    late = {**ev("Quiz", 8, 0, 0, day=TUE), "due": True}
    assert q.say_due(events(late, essay), NOW, TUE, "today") == "Due today: Quiz at 8 AM (late) and Essay at 9 PM."
    assert q.say_due([], NOW, TUE, "").startswith("Nothing due in the next two weeks")


def test_classes_are_what_ledger_calls_classes():
    lab = {**ev("Physics", 9, 0, 60, day=TUE + dt.timedelta(days=1)), "due": False}
    data = {"events": events(ev("First robotics", 17, 30, 150, day=TUE), lab), "first": "2026-12-22"}
    assert q.say(q.understand("what class do I have next?", homework=True), "", data, NOW) == "Next: Physics tomorrow at 9 AM."
    assert q.say(q.understand("what classes do I have today", homework=True), "", {**data, "events": data["events"][:1]}, NOW) == "No classes today."


def test_other_answers():
    assert q.say(q.Ask("time"), now=NOW) == "It's 5:02 PM." and q.say(q.Ask("date"), now=NOW) == "It's Tuesday, December 22."
    assert q.say(q.Ask("battery"), "battery: 80%, on battery, about 6h05m left") == "Battery's at 80%, on battery, with about 6 h 5 min left."
    assert q.say(q.Ask("battery"), "battery: none (desktop Mac?)") is None
    assert q.say(q.Ask("volume"), "sound: output volume 40% (muted)") == "The volume's at 40%, but muted."
    assert q.say(q.Ask("volume"), "28\n") == "The volume's at 28% now." and q.say(q.Ask("volume"), "error") is None
    assert q.say(q.Ask("next"), "No idea", {}) is None                 # not what it expected: the agent does it


async def test_the_calendar_tool_hands_over_its_events(tmp_path):
    day = dt.date.today()
    ctx = make_ctx(tmp_path, bridge=CalBridge({"calendar_events": {"events": [ev("Dentist", 9, day=day)], "truncated": False}}))
    r = await cal.CalendarEvents().run({"when": "today"}, ctx)
    assert r.ok and [e["title"] for e in r.data["events"]] == ["Dentist"] and r.data["first"] == day.isoformat()


class Policy:
    guest = None

    def __init__(self, action="allow"):
        self.action, self.seen = action, []

    def decide(self, p):
        from timmy_core.safety.policy import Action
        self.seen.append(p.tool)
        return type("D", (), {"action": Action(self.action), "tier": 0, "rule": "t"})()


async def test_a_question_reaches_no_model(tmp_path, monkeypatch):
    s, ev_, mgr = make(tmp_path)
    s._policy = Policy()
    monkeypatch.setattr("timmy_core.tools.system._SECTIONS", {"battery": lambda: ["battery: 80%, plugged in"]})
    s._tool_ctx = lambda bridge: make_ctx(tmp_path)
    r = await s.handle("What's my battery at?", modality="voice")
    assert r.text == "Battery's at 80%, plugged in." and r.spoken and mgr.ensured == [] and FakeAgent.runs == []
    assert s.policy.seen == ["system_info"] and [e.kind for e in ev_][-1] == "final"
    assert (await s.handle("what time is it?")).text.startswith("It's ") and mgr.ensured == []


async def test_a_refused_step_goes_the_normal_way(tmp_path):
    s, _, _ = make(tmp_path)
    s._policy = Policy("ask")          # the robot turning the volume down, say
    await s.handle("turn the volume down")
    assert [a.request for a in FakeAgent.runs] == ["turn the volume down"]


@pytest.mark.parametrize("text,many", [
    ("What do I have next?", False), ("what's my next class", False), ("open Notes, next write hello", True), ("find it. Next, email it", True),
    ("find the file and next rename it", True), ("remind me next Friday", False), ("what about dinner, next week?", False)])
def test_next_is_not_always_a_step(text, many):
    assert is_multi_step(text) is many


def test_the_calendar_opens_for_whats_next():
    assert pick("What class do I have next?") == ["calendar"] and pick("what's next") == ["calendar"] and pick("what do I have next to the sofa") == []


async def test_rare_line_breaks_dont_cut_a_reply():
    chunk = "data: " + json.dumps({"t": "a\u2028b\u0085c ü"}, ensure_ascii=False)
    raw = (chunk + "\r\n\ndata: [DONE]").encode()

    class R:
        async def aiter_bytes(self):
            for i in range(0, len(raw), 3):         # cut in the middle of characters too
                yield raw[i:i + 3]
    lines = [x async for x in sse_lines(R())]
    assert json.loads(lines[0][6:])["t"] == "a\u2028b\u0085c ü" and lines[-1] == "data: [DONE]"


def test_questions_about_a_busy_mac_open_system_info():
    for text in ("Which app is using the most memory?", "what's eating my ram", "why is my mac so slow", "what is using the most cpu"):
        assert pick(text) == ["system-info"], text
    assert pick("write a poem about the memory of summer") == []
