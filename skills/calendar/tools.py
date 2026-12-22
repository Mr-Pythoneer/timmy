"""calendar_events for the calendar skill: read events (Tier 0: it only looks).

Timmy.app answers through EventKit, macOS's calendar interface: repeating events included, and macOS itself asks
the user for calendar access the first time. It replaced an AppleScript recipe (DECISIONS D-43) that asked
Calendar to filter every event ever saved and was killed after 30 s.
"""
from __future__ import annotations

import datetime as dt
import re

from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, params, short
from timmy_core.tools.ui import bridge_call

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MAX_DAYS = 62


def parse_when(text: str, today: dt.date) -> tuple[dt.date, int] | None:
    """The user's words → (first day, number of days). None if it isn't understood."""
    t = re.sub(r"[?.!,]|\b(on|the|my|for|of|at)\b", " ", str(text or "today").lower())
    t = re.sub(r"\s+", " ", t).strip()
    if t in ("", "today", "tonight", "now", "this morning", "this afternoon", "this evening"):
        return today, 1
    if t.startswith("tomorrow"):
        return today + dt.timedelta(days=1), 1
    if t.startswith("yesterday"):
        return today - dt.timedelta(days=1), 1
    if t == "day after tomorrow":
        return today + dt.timedelta(days=2), 1
    if t in ("next", "upcoming", "soon", "next event", "next meeting", "next appointment"):
        return today, 14
    if t in ("week", "this week", "rest this week"):
        return today, 7 - today.weekday()                       # through Sunday
    if t == "next week":
        return today + dt.timedelta(days=7 - today.weekday()), 7
    if t in ("weekend", "this weekend"):
        sat = today + dt.timedelta(days=max(0, 5 - today.weekday()))
        return sat, 7 - sat.weekday()
    if t in ("month", "this month"):
        return today, ((today.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - today).days
    m = re.fullmatch(r"(?:next )?(\d{1,2}) days?", t)
    if m:
        return today, max(1, min(int(m.group(1)), MAX_DAYS))
    m = re.fullmatch(r"(this |next )?(\w{3,9})", t)
    if m:
        hit = [i for i, d in enumerate(DAYS) if d.startswith(m.group(2))]
        if len(hit) == 1:
            ahead = (hit[0] - today.weekday()) % 7
            if m.group(1) == "next " and ahead == 0:
                ahead = 7
            return today + dt.timedelta(days=ahead), 1
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:t.*| .*)?", t)
    try:
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))), 1
        m = re.fullmatch(r"([a-z]{3,9}) (\d{1,2})(?:st|nd|rd|th)?", t)
        md = (m.group(1), m.group(2)) if m else None
        if md is None and (m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)? ([a-z]{3,9})", t)):
            md = (m.group(2), m.group(1))
        if md and md[0][:3] in MONTHS:
            d = dt.date(today.year, MONTHS.index(md[0][:3]) + 1, int(md[1]))
            return (d if d >= today else d.replace(year=today.year + 1)), 1
    except ValueError:
        pass
    return None


def _day(d: dt.date, today: dt.date) -> str:
    rel = {0: " (today)", 1: " (tomorrow)", -1: " (yesterday)"}.get((d - today).days, "")
    return f"{d:%A, %B} {d.day}{rel}"


def _time(t: dt.datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


def format_events(events: list[dict], first: dt.date, days: int, now: dt.datetime) -> str:
    """One line per event, grouped by day, in order. Says which are over, on now, and next."""
    today, last = now.date(), first + dt.timedelta(days=days - 1)
    rows, seen = [], set()
    for e in events:
        try:
            s, f = dt.datetime.fromtimestamp(float(e["start"])), dt.datetime.fromtimestamp(float(e["end"]))
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        key = (" ".join(str(e.get("title") or "").lower().split()), s, f)
        if key in seen:
            continue                # the same holiday or class in several calendars is one event to the user
        seen.add(key)
        rows.append((s, f, bool(e.get("all_day")), e))
    rows.sort(key=lambda r: (max(r[0].date(), first), not r[2], r[0]))
    span = _day(first, today) + ("" if days == 1 else f" to {_day(last, today)}")
    head = f"Calendar for {span}. It is now {_time(now)} on {_day(now.date(), today)}."
    if not rows:
        return f"{head}\nNo events."
    out, shown, next_said = [f"{head}\n{len(rows)} event{'s' if len(rows) != 1 else ''}:"], None, False
    for s, f, all_day, e in rows:
        d = max(s.date(), first)
        if d != shown:
            out.append(f"{_day(d, today)}:")
            shown = d
        note = ""
        if not all_day:
            if f <= now:
                note = " [over]"
            elif s <= now:
                note = " [on now]"
            elif not next_said:
                note, next_said = " [next]", True
        end = _time(f) if f.date() == s.date() else f"{_time(f)} {_day(f.date(), today)}"
        when = "all day" if all_day else _time(s) if s == f else f"{_time(s)} to {end}"
        where = f", at {short(e['location'], 80)}" if e.get("location") else ""
        out.append(f"- {when}: {short(e.get('title') or '(no title)', 120)}{where}{note}")
    return "\n".join(out)


class CalendarEvents(Tool):
    name = "calendar_events"
    category = "os"
    description = ("Read the user's calendar. when: today, tomorrow, friday, this week, next week, next (what's coming up), "
                   "'dec 24' or 2026-12-24.")
    parameters = params({"when": {"type": "string", "default": "today"}}, [])
    timeout_s = 75      # the first time, macOS asks the user for access
    priority = 7

    def tier_hint(self, args, ctx) -> Tier:
        return Tier.READ

    def plain(self, args) -> str:
        return f"Read your calendar ({short(args.get('when') or 'today', 40)})."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        now = dt.datetime.now()
        got = parse_when(args.get("when") or "today", now.date())
        if got is None:
            return ToolResult(ok=False, output="I didn't understand that day. Use today, tomorrow, a weekday, this week, "
                                               "next week, next, or a date like 2026-12-24.", data={"error": "bad_when"})
        first, days = got
        midnight = dt.datetime.combine(first, dt.time())
        end = dt.datetime.combine(first + dt.timedelta(days=days), dt.time())
        res, err = await bridge_call(ctx, "calendar_events", start=midnight.timestamp(), end=end.timestamp(), timeout=70)
        if err is not None:
            code = (err.data or {}).get("error")
            if code == "no_bridge":
                err.output = "Timmy.app isn't running, and only it can read the calendar. Tell the user to open Timmy.app."
            elif code == "permission_denied":
                err.output = ("macOS isn't letting Timmy read the calendar. Tell the user to turn on Timmy (Full Access) in "
                              "System Settings → Privacy & Security → Calendars, then ask again.")
            err.output += " Don't try AppleScript or another way."
            return err
        events = [e for e in res.get("events") or [] if isinstance(e, dict)]
        text = format_events(events, first, days, now)
        if res.get("truncated"):
            text += "\n(There are more; ask for fewer days.)"
        return ToolResult(ok=True, output=text, untrusted=True, source="calendar",
                          data={"count": len(events), "first": first.isoformat(), "days": days})
