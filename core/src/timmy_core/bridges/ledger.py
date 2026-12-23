"""Ledger, the user's own calendar: classes and class notes from its database (read-only), and ledger:// links.
Assignments come from Tax Collector's list, as in Ledger itself: its own feed can't say what's already handed in."""
import datetime as dt
from pathlib import Path

from ._shared import LIKE_WORDS, clock, day_of, like_words, open_link, owed, owed_line, pick_owed, when
from .lib import Bridge, limit, sqlite_rows

DB = Path("~/Library/Application Support/Ledger/ledger.sqlite").expanduser()

bridge = Bridge("Ledger", "io.github.mrpythoneer.ledger", keep_open=True, about="""
The user's school calendar. classes is one day with rooms, next_class when a course meets again, due the homework not handed
in, class_notes the notes from a course. open_day and open_assignment show it in Ledger. For meetings and other events use
calendar_events.""")

COLS = "coalesce(course, title), start, \"end\", kind, coalesce(room, location, ''), coalesce(period, '')"
TIMED = "removed_at is null and all_day = 0 and kind in ('class', 'other')"      # the school's feed lists every meeting, no repeat rules


def _span(day: dt.date) -> tuple[float, float]:
    return tuple(dt.datetime.combine(day + dt.timedelta(days=n), dt.time()).timestamp() for n in (0, 1))


@bridge.tool(0)
def classes(day: str = "today") -> str:
    """Classes and school activities on a day, with times and rooms. day: today, tomorrow, friday or 2026-12-24."""
    d = day_of(day)
    lo, hi = _span(d)
    rows = sqlite_rows(DB, f"select {COLS} from events where {TIMED} and start >= ? and start < ? order by start", (lo, hi))
    labels = sqlite_rows(DB, "select distinct title from events where removed_at is null and kind in ('holiday', 'rotation') and start < ? and \"end\" > ?", (hi, lo))
    head = f"{d:%A, %B} {d.day}" + (f" ({', '.join(r[0] for r in labels)})" if labels else "")
    return f"{head}:\n" + "\n".join(
        f"- {clock(dt.datetime.fromtimestamp(s))} to {clock(dt.datetime.fromtimestamp(e))}: {name}" + (f", {room}" if room else "")
        + (f" [{period}]" if period else "") + ("" if kind == "class" else " (activity)") for name, s, e, kind, room, period in rows) if rows else f"{head}: no classes."


@bridge.tool(0)
def next_class(course: str = "", count: int = 1) -> str:
    """When a course meets next, and where. Without a course: the next class of all."""
    named = f"and not exists (select 1 from {LIKE_WORDS} w where coalesce(course, title) not like w.value escape '\\')" if course.strip() else ""
    rows = sqlite_rows(DB, f"select {COLS} from events where {TIMED} and start > ? {named} order by start limit ?",
                       (dt.datetime.now().timestamp(), *([like_words(course)] if named else []), limit(count, 20)))
    return "\n".join(f"- {name}: {when(s)}" + (f", {room}" if room else "") for name, s, _, _, room, _ in rows) or "Nothing like that is coming up in Ledger."


@bridge.tool(0)
def due(days: int = 7, course: str = "") -> str:
    """Assignments not handed in yet: the late ones, and those due in the next days."""
    end = dt.datetime.now() + dt.timedelta(days=limit(days, 365))
    rows = [t for t in owed() if t["due"] <= end and course.strip().casefold() in (t["course"] or t["title"]).casefold()]
    return "\n".join(owed_line(t) for t in rows) or f"Nothing is due in the next {limit(days, 365)} days."


@bridge.tool(0)
def class_notes(course: str, count: int = 10) -> str:
    """The notes taken in a course, newest first, and which have homework. Read one with Trilium Notes."""
    rows = sqlite_rows(DB, f"""select title, course_title, class_date, has_homework, note_id from trilium_notes where not exists
        (select 1 from {LIKE_WORDS} w where course_title not like w.value escape '\\') order by class_date desc, session_start desc limit ?""", (like_words(course), limit(count)))
    return "\n".join(f"- {day}: {title} ({name}) [{i}]" + (" has homework" if hw else "") for title, name, day, hw, i in rows) or "There are no notes for that course."


@bridge.tool(1)
def open_day(day: str = "today") -> str:
    """Show a day in Ledger."""
    d = day_of(day)
    open_link(f"ledger://day/{d.isoformat()}", bridge.path)
    return f"Ledger shows {d:%A, %B} {d.day}."


@bridge.tool(1)
def open_assignment(title: str) -> str:
    """Show one assignment that's still due in Ledger."""
    t = pick_owed(title)
    open_link(f"ledger://task/{t['id']}", bridge.path)
    return f"Ledger shows {t['title']}."


SAMPLES = {"classes": {"day": "tomorrow"}, "next_class": {"course": "math", "count": 2}, "due": {"days": 14}, "class_notes": {"course": "a", "count": 2},
           "open_day": {"day": "2026-12-24"}, "open_assignment": {"title": "Essay"}}
