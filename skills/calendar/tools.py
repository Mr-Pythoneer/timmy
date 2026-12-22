"""calendar_events for the calendar skill: read events (Tier 0: it only looks).

Timmy.app answers through EventKit, macOS's calendar interface: repeating events included, and macOS itself asks
the user for calendar access the first time. It replaced an AppleScript recipe (DECISIONS D-43) that asked
Calendar to filter every event ever saved and was killed after 30 s.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import sqlite3
import urllib.request
from pathlib import Path

from timmy_core.defaults import Defaults
from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, cfg_home, params, short
from timmy_core.tools.ui import bridge_call

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MAX_DAYS = 62

# Ledger (the user's own calendar app) publishes its classes and assignments for other apps, on this Mac only.
LEDGER_FEED = "http://127.0.0.1:47621/ledger.ics"
LEDGER_DB = Path("~/Library/Application Support/Ledger/ledger.sqlite")
LEDGER_ID = "io.github.mrpythoneer.ledger"
LEDGER_UID = "@ledger.local"
FEED_MAX = 5_000_000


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


def parse_feed(ics: str) -> list[dict]:
    """Ledger's feed -> events. An assignment has no end: it is due at its start."""
    out = []
    for block in re.sub(r"\r?\n[ \t]", "", ics).split("BEGIN:VEVENT")[1:]:
        f = dict(re.findall(r"^([A-Z-]+)[^:\r\n]*:(.*?)\r?$", block.split("END:VEVENT")[0], re.M))
        try:
            start, end = (dt.datetime.strptime(f[k], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
                          for k in ("DTSTART", "DTEND" if "DTEND" in f else "DTSTART"))
        except (KeyError, ValueError):
            continue
        title, place = (re.sub(r"\\(.)", lambda m: " " if m.group(1) in "nN" else m.group(1), f.get(k, ""))
                        for k in ("SUMMARY", "LOCATION"))
        out.append({"title": title.removeprefix("◆").strip(), "start": start, "end": end, "location": place,
                    "all_day": False, "due": "DTEND" not in f})
    return out


def _get_feed() -> str | None:
    try:
        # straight to this Mac: no proxy, and nothing but a calendar counts
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(LEDGER_FEED, timeout=3) as r:
            text = r.read(FEED_MAX).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    return text if text.startswith("BEGIN:VCALENDAR") else None


async def ledger_feed(start_app: bool = True) -> list[dict] | None:
    """What Ledger shares. Starts Ledger in the background if it isn't running. None if it doesn't answer."""
    text = await asyncio.to_thread(_get_feed)
    if text is None and start_app and "PYTEST_CURRENT_TEST" not in os.environ:
        from timmy_core.tools.system import _run
        if (await _run(["/usr/bin/open", "-g", "-b", LEDGER_ID], timeout_s=10))["exit_code"] == 0:
            for _ in range(16):
                await asyncio.sleep(0.5)
                if (text := await asyncio.to_thread(_get_feed)) is not None:
                    break
    return None if text is None else parse_feed(text)


def ledger_calendars(db: Path = LEDGER_DB) -> set[str] | None:
    """The Apple calendars the user picked in Ledger. None = unknown, so all of them count."""
    try:
        con = sqlite3.connect(f"file:{db.expanduser()}?mode=ro", uri=True, timeout=1)
        try:
            row = con.execute("select value from kv where key = 'appleCalendars'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return {x for x in row[0].split(",") if x} if row and isinstance(row[0], str) else None


def as_ledger(feed: list[dict], apple: list[dict], chosen: set[str] | None) -> tuple[list[dict], list[dict]]:
    """What Ledger shows: its classes and assignments, plus the Apple calendars picked in it. Also returns events in
    the user's other own calendars, which Ledger leaves out (so an event Timmy just added is never "gone")."""
    apple = [e for e in apple if not str(e.get("uid") or "").endswith(LEDGER_UID) and e.get("calendar") != "Ledger"]
    shown = [e for e in apple if chosen is None or not e.get("calendar_id") or e["calendar_id"] in chosen]
    return feed + shown, [e for e in apple if e not in shown and e.get("writable")]


def in_order(events: list[dict], first: dt.date) -> list[tuple[dt.datetime, dt.datetime, bool, dict]]:
    """(start, end, all day, event), each event once, in the order of the day."""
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
    return rows


def plain_events(events: list[dict], first: dt.date) -> list[dict]:
    """The same, for quickanswer.py to put into a sentence."""
    return [{"title": short(e.get("title") or "", 80), "location": short(e.get("location") or "", 80), "start": s, "end": f,
             "all_day": all_day, "due": bool(e.get("due")),
             "class": e.get("due") is False} for s, f, all_day, e in in_order(events, first)]


def format_events(events: list[dict], first: dt.date, days: int, now: dt.datetime) -> str:
    """One line per event, grouped by day, in order. Says which are over, on now, and next."""
    today, last = now.date(), first + dt.timedelta(days=days - 1)
    rows = in_order(events, first)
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
        if e.get("due"):
            out.append(f"- due {_time(s)}: {short(e.get('title') or '(no title)', 120)} (assignment, not handed in"
                       f"{', LATE' if s <= now else ''})")
            continue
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
    description = ("Read the user's calendar (with Ledger: also classes, homework and what's due). when: today, tomorrow, friday, this week, next week, next (what's coming up), "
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
        ledger = Defaults.load(cfg_home(ctx.cfg)).calendar == "ledger"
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
            if ledger and (feed := await ledger_feed()) is not None:     # Ledger's own part needs no permission
                here = [e for e in feed if midnight.timestamp() <= e["start"] < end.timestamp()]
                return ToolResult(ok=True, output=format_events(here, first, days, now) + "\nOnly Ledger's classes and "
                                  "assignments; the user's other events are missing: " + err.output,
                                  untrusted=True, source="calendar", data={"count": len(here), "first": first.isoformat(), "days": days,
                                        "events": plain_events(here, first), "partial": "Only Ledger's part. I can't read your other calendars."})
            err.output += " Don't try AppleScript or another way."
            return err
        events = [e for e in res.get("events") or [] if isinstance(e, dict)]
        more = partial = ""
        if ledger:
            feed = await ledger_feed()
            if feed is None:
                partial = "Ledger didn't answer, so classes and homework are missing."
                more = ("\nLedger didn't answer, so classes and assignments are missing; this is Apple Calendar only. Tell the "
                        "user (in Ledger's Settings, the Ledger calendar under For Other Apps must be on).")
            else:
                lo, hi = midnight.timestamp(), end.timestamp()
                here = [e for e in feed if lo <= e["start"] < hi]
                events, hidden = as_ledger(here, events, ledger_calendars())
                last = max((e["start"] for e in feed), default=0)
                if first + dt.timedelta(days=days - 1) > now.date() + dt.timedelta(days=21):
                    more = "\nLedger shares classes and assignments only three weeks ahead" + (
                        f" (the last one is {_day(dt.datetime.fromtimestamp(last).date(), now.date())})." if last else ".")
                if hidden:
                    more += "\nOnly in Apple Calendar, not shown in Ledger: " + "; ".join(
                        f"{short(e.get('title') or '(no title)', 60)} ({_day(dt.datetime.fromtimestamp(e['start']).date(), now.date())}, "
                        f"{'all day' if e.get('all_day') else _time(dt.datetime.fromtimestamp(e['start']))})" for e in hidden[:5]) + "."
        text = format_events(events, first, days, now) + more
        if ledger:
            text = text.replace("Calendar for", "Ledger, the user's calendar, for", 1)
        if res.get("truncated"):
            text += "\n(There are more; ask for fewer days.)"
        return ToolResult(ok=True, output=text, untrusted=True, source="calendar",
                          data={"count": len(events), "first": first.isoformat(), "days": days,
                                "events": plain_events(events, first), "partial": partial})
