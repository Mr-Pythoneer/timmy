"""Everyday questions with one obvious answer, given by code: what's next, today, the battery, the time, the volume.

Measured 2026-12-22 on a real "What do I have next?": 2 minutes 15 seconds. The model planned, read Reminders, found the
answer in the calendar, kept looking in Notes, and broke down. Nothing in that question needs a model. The tool is the
same one the agent would use, with the same policy and the same log (session.py `_quick_action`), and it takes under a second.

Strict on purpose, like quickmath.py: the whole request has to fit a pattern. "What do I have next to the printer?" doesn't,
so it takes the normal way. Better slow than the right speed for the wrong question.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

_LEAD = re.compile(r"^(?:(?:hey|hi|ok|okay|so|and|um+|uh+)\b[\s,]*)*(?:timmy\b[\s,]*)?(?:(?:can|could|would) you\s+)?(?:please\s+)?"
                   r"(?:(?:tell me|show me|check|let me know)\s+)?", re.I)
_TAIL = re.compile(r"(?:[\s,]+(?:please|timmy|right now|now|for me))*[\s?.!]*$", re.I)
_IS = r"(?:'s|s| is)"
_DAY = r"(?:on |for )?(?P<day>today|tonight|tomorrow|(?:this |next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day)"
_HAVE = r"(?:do i have|have i got|i have|i've got)"


def _rx(*alternatives: str) -> re.Pattern:
    return re.compile("|".join(f"(?:{a})" for a in alternatives), re.I)


NEXT = _rx(rf"what{_IS} (?:coming )?(?:up )?next(?: on my (?:calendar|schedule|agenda))?", rf"what{_IS} coming up",
           rf"what(?: event| thing)? {_HAVE} (?:coming up )?next", rf"what {_HAVE} coming up", r"what am i doing next",
           rf"wh(?:at|en){_IS} my next (?:event|thing)", rf"wh(?:at|en){_IS} the next (?:event|thing) on my (?:calendar|schedule|agenda)")
DAY = [re.compile(p, re.I) for p in (
    rf"what{_IS} on (?:my (?:calendar|schedule|agenda) )?{_DAY}", rf"what{_IS} (?:on )?my (?:calendar|schedule|agenda) (?:like )?{_DAY}",
    rf"what (?:events )?{_HAVE} (?:on |planned |scheduled |going on )?(?:on my calendar )?{_DAY}",
    rf"(?:do i have|have i got) (?:anything|any events|something)(?: on| planned| scheduled| going on)?(?: on my calendar)? {_DAY}",
    rf"what does my (?:day|calendar|schedule) look like(?: {_DAY})?", rf"what{_IS} on my (?:calendar|schedule|agenda)", rf"what{_IS} my (?:schedule|agenda)")]
DUE = [re.compile(p, re.I) for p in (
    rf"what{_IS} due {_DAY}", rf"what (?:homework|assignments?) {_HAVE}(?: due)?(?: {_DAY})?", rf"(?:do i have|have i got) (?:any )?(?:homework|assignments?)(?: due)?(?: {_DAY})?",
    rf"what (?:homework|assignments?) (?:is|are) due(?: {_DAY})?")]
CLASS_NEXT = _rx(rf"(?:what|which) class {_HAVE} (?:coming up )?next", rf"wh(?:at|en){_IS} my next class", r"what class is next", r"what class am i in next")
CLASS_DAY = [re.compile(p, re.I) for p in (rf"(?:what|which) classes {_HAVE} {_DAY}", rf"(?:do i have|have i got) (?:any )?class(?:es)? {_DAY}",
                                          rf"what are my classes {_DAY}")]
TIME = _rx(r"what time is it", rf"what{_IS} the time")
DATE = _rx(r"what day is it(?: today)?", rf"what{_IS} (?:the|today's) date(?: today)?", r"what date is it(?: today)?", r"what day is today")
BATTERY = _rx(rf"what{_IS} (?:my|the) battery(?: at| level| percentage)?(?: at)?", r"how much battery (?:do i have|have i got|is)(?: left)?",
              rf"how{_IS} (?:my|the) battery", r"battery(?: level)?")
VOLUME = _rx(rf"what{_IS} (?:my|the) volume(?: at| level)?(?: at)?")
TURN = re.compile(r"(?:turn |bring |put )?(?:the |my )?(?:volume|sound) (?P<way>up|down)(?: a (?:bit|little))?|turn (?P<way2>up|down) the (?:volume|sound)(?: a (?:bit|little))?", re.I)
SET = re.compile(r"(?:set|turn|put) (?:the |my )?(?:volume|sound) (?:up |down )?(?:to|at) (?P<n>\d{1,3})(?: ?%| percent)?", re.I)


@dataclass(frozen=True)
class Ask:
    kind: str                       # next | day | due | class | classes | time | date | battery | volume
    tool: str = ""                  # calendar_events | system_info | applescript; "" = the clock is enough
    args: dict[str, Any] = field(default_factory=dict)
    day: str = ""


def _volume(change: str) -> Ask:
    script = (f"set volume output volume {change}\nreturn output volume of (get volume settings)")
    return Ask("volume", "applescript", {"language": "applescript", "script": script})


def understand(text: str, *, homework: bool = False) -> Ask | None:
    """What was asked, if the whole request is one of these. ``homework``: the calendar knows assignments (Ledger)."""
    t = " ".join(str(text or "").replace("’", "'").split())
    if not 0 < len(t) <= 90:
        return None
    t = _TAIL.sub("", _LEAD.sub("", t, count=1), count=1).strip()
    if NEXT.fullmatch(t):
        return Ask("next", "calendar_events", {"when": "next"})
    if homework and CLASS_NEXT.fullmatch(t):
        return Ask("class", "calendar_events", {"when": "next"})
    for patterns, kind in ((DAY, "day"), (DUE, "due"), (CLASS_DAY, "classes")):
        if kind != "day" and not homework:
            continue
        for p in patterns:
            if m := p.fullmatch(t):
                day = (m.groupdict().get("day") or "").lower()
                when = day or ("today" if kind == "day" else "next")
                return Ask(kind, "calendar_events", {"when": when}, day or ("today" if kind == "day" else ""))
    if TIME.fullmatch(t):
        return Ask("time")
    if DATE.fullmatch(t):
        return Ask("date")
    if BATTERY.fullmatch(t):
        return Ask("battery", "system_info", {"what": "battery"})
    if VOLUME.fullmatch(t):
        return Ask("volume", "system_info", {"what": "sound"})
    if m := TURN.fullmatch(t):
        sign = "+" if (m["way"] or m["way2"]).lower() == "up" else "-"
        return _volume(f"((output volume of (get volume settings)) {sign} 12)")       # macOS keeps it within 0-100
    if (m := SET.fullmatch(t)) and int(m["n"]) <= 100:
        return _volume(m["n"])
    return None


# ---------- saying it ----------

def _clock(t: dt.datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def _on(day: dt.date, today: dt.date) -> str:
    away = (day - today).days
    return {0: "today", 1: "tomorrow"}.get(away, f"on {day:%A}" if 1 < away < 7 else f"on {day:%A, %B} {day.day}")


def _soon(minutes: int) -> str:
    if minutes < 1:
        return "right now"
    if minutes < 60:
        return f"in {minutes} minute{'s' * (minutes != 1)}"
    h, m = divmod(minutes, 60)
    return f"in {h} hour{'s' * (h != 1)}" + (f" {m} minutes" if m >= 5 else "")


def _list(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + (", and " if len(parts) > 2 else " and ") + parts[-1]


def _named(e: dict) -> str:
    return e["title"] or "something without a name"


def say_next(events: list[dict], now: dt.datetime, what: str = "Nothing on your calendar") -> str:
    timed = [e for e in events if not e["all_day"] and not e["due"]]
    on = [e for e in timed if e["start"] <= now < e["end"]]
    ahead = [e for e in timed if e["start"] > now]
    out = []
    if on:
        out.append(f"{_named(on[0])} is on now, until {_clock(on[0]['end'])}.")
    if ahead:
        e = ahead[0]
        together = [x for x in ahead if x["start"] == e["start"]]
        names, today = _list([_named(x) for x in together[:3]]), e["start"].date() == now.date()
        minutes = round((e["start"] - now).total_seconds() / 60)
        when = f"at {_clock(e['start'])}" + (f", {_soon(minutes)}" if today else "")
        where = f", in {e['location']}" if e["location"] and len(together) == 1 and len(e["location"]) <= 40 else ""
        out.append(f"{'After that' if on else 'Next'}: {names} {'' if today else _on(e['start'].date(), now.date()) + ' '}{when}{where}.")
    elif not on:
        out.append(f"{what} for the next two weeks.")
    limit = ahead[0]["start"] if ahead else now + dt.timedelta(days=1)
    due = [e for e in events if e["due"] and now < e["start"] <= max(limit, now + dt.timedelta(hours=12))]
    if due:
        out.append("Due " + _list([f"{_on(e['start'].date(), now.date())} at {_clock(e['start'])}: {_named(e)}" for e in due[:3]]) + ".")
    return " ".join(out)


def say_day(events: list[dict], now: dt.datetime, first: dt.date, word: str, classes: bool = False) -> str:
    today = first == now.date()
    name = "tonight" if word == "tonight" else _on(first, now.date())
    if word == "tonight":
        evening = dt.datetime.combine(first, dt.time(17))
        events = [e for e in events if e["due"] or e["all_day"] or e["end"] > evening]
    timed = [e for e in events if not e["all_day"] and not e["due"]]
    left = [e for e in timed if e["end"] > now] if today else timed
    over = len(timed) - len(left)
    due = [e for e in events if e["due"]]
    out = []
    if left:
        items = [f"{_named(e)} " + (f"until {_clock(e['end'])}" if e["start"] <= now else f"at {_clock(e['start'])}") for e in left[:8]]
        out.append(f"{'Still to come' if over else 'You have'} {name}: {_list(items)}." + (f" And {len(left) - 8} more." if len(left) > 8 else ""))
    else:
        out.append(f"No {'more ' if over else ''}classes {name}." if classes else f"Nothing {'else ' if over else ''}on your calendar {name}.")
    if due:
        out.append("Due: " + _list([f"{_named(e)} at {_clock(e['start'])}" for e in due[:6]]) + ".")
    whole = [e for e in events if e["all_day"]]
    if whole:
        out.append("All day: " + _list([_named(e) for e in whole[:4]]) + ".")
    return " ".join(out)


def say_due(events: list[dict], now: dt.datetime, first: dt.date, word: str) -> str:
    due = [e for e in events if e["due"] and (e["start"] > now or first == now.date())]
    if not due:
        return f"Nothing due {_on(first, now.date()) if word else 'in the next two weeks'}, as far as Ledger knows."
    items = [f"{_named(e)} {'' if word else _on(e['start'].date(), now.date()) + ' '}at {_clock(e['start'])}"
             + (" (late)" if e["start"] <= now else "") for e in due[:6]]
    return "Due" + (f" {_on(first, now.date())}" if word else "") + f": {_list(items)}." + (f" And {len(due) - 6} more." if len(due) > 6 else "")


def say(ask: Ask, output: str = "", data: dict | None = None, now: dt.datetime | None = None) -> str | None:
    """The answer in a sentence or two. None if the tool's result isn't what this expected: then the agent does it."""
    now, data = now or dt.datetime.now(), data or {}
    if ask.kind == "time":
        return f"It's {now.strftime('%I:%M %p').lstrip('0')}."
    if ask.kind == "date":
        return f"It's {now:%A, %B} {now.day}."
    if ask.kind == "battery":
        m = re.fullmatch(r"battery: (\d+)%, (plugged in|on battery)(?:, about (\d+)h(\d\d)m left)?", output.strip())
        if not m:
            return None
        left = f", with about {int(m[3])} h {int(m[4])} min left" if m[3] else ""
        return f"Battery's at {m[1]}%, {m[2]}{left}."
    if ask.kind == "volume":
        if m := re.fullmatch(r"sound: output volume (\d+)%( \(muted\))?", output.strip()):
            return f"The volume's at {m[1]}%" + (", but muted." if m[2] else ".")
        m = re.fullmatch(r"(\d{1,3})", output.strip())
        return f"The volume's at {m[1]}% now." if m else None
    events = data.get("events")
    if not isinstance(events, list) or not data.get("first"):
        return None
    first = dt.date.fromisoformat(data["first"])
    if ask.kind in ("class", "classes"):
        events = [e for e in events if e.get("class")]
        said = say_next(events, now, "No classes") if ask.kind == "class" else say_day(events, now, first, ask.day, classes=True)
        return said + (f" ({data['partial']})" if data.get("partial") else "")
    said = (say_next(events, now) if ask.kind == "next" else say_due(events, now, first, ask.day) if ask.kind == "due"
            else say_day(events, now, first, ask.day))
    return said + (f" ({data['partial']})" if data.get("partial") else "")
