"""Reminders, through its AppleScript dictionary. Properties are fetched per list in one go; one by one is very slow."""
from datetime import datetime, timedelta

from ._rows import rows, when
from .lib import Bridge, BridgeError, limit

bridge = Bridge("Reminders", "com.apple.reminders", about="""
open_reminders shows what's still to do, for one list or all, and only what's due soon if days is given.
add_reminder makes one; with a time it also rings. complete_reminder ticks one off by its title or id.""")


@bridge.tool(0)
def reminder_lists() -> str:
    """The names of the lists and how many open reminders each has."""
    return "\n".join(f"{n}: {c} open" for n, c in rows(bridge, '''repeat with i from 1 to count of lists
set l to list i
set out to out & name of l & fs & (count of (reminders of l whose completed is false)) & rs
end repeat''', launch=True, timeout=60)) or "There are no lists."


@bridge.tool(0)
def open_reminders(list_name: str = "", days: int = 0, count: int = 30) -> str:
    """Reminders that aren't done. days: only those due within that many days or overdue; 0 means all, 1 means today."""
    got = rows(bridge, '''set want to item 1 of argv
if want is not "" and not (exists list want) then error "There is no list called " & want & "."
repeat with i from 1 to count of lists
set l to list i
if want is "" or name of l is want then
set ln to name of l
set ns to name of (reminders of l whose completed is false)
if (count of ns) > 0 then
set ds to due date of (reminders of l whose completed is false)
set xs to id of (reminders of l whose completed is false)
repeat with j from 1 to count of ns
set d to item j of ds
if d is missing value then
set dt to ""
else
set dt to (d as «class isot») as string
end if
set out to out & item j of ns & fs & dt & fs & ln & fs & item j of xs & rs
end repeat
end if
end if
end repeat''', list_name.strip(), launch=True, timeout=90)
    if days > 0:
        end = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=min(days, 3650))).isoformat()
        got = [r for r in got if r[1] and r[1] < end]
    got.sort(key=lambda r: r[1] or "9")
    n = limit(count)
    lines = [f"{r[0]}{', due ' + when(r[1]).removesuffix(' 00:00') if r[1] else ''} (list {r[2]}), id {r[3]}" for r in got[:n]]
    if len(got) > n:
        lines.append(f"… and {len(got) - n} more")
    return "\n".join(lines) or "Nothing open there."


@bridge.tool(2)
def add_reminder(title: str, due: str = "", list_name: str = "", notes: str = "") -> str:
    """Add a reminder. due: 2026-12-24 for a day, or 2026-12-24 17:00 to ring at that time. Without a list: the usual one."""
    if not title.strip():
        raise BridgeError("The reminder needs a title.")
    kind, parts = "none", (0, 0, 0, 0)
    if due.strip():
        try:
            d = datetime.fromisoformat(due.strip()).replace(tzinfo=None)
        except ValueError:
            raise BridgeError("due looks like 2026-12-24 or 2026-12-24 17:00.") from None
        kind = "day" if len(due.strip()) <= 10 else "time"
        if (d.date() < datetime.now().date()) if kind == "day" else (d < datetime.now()):
            raise BridgeError(f"{due.strip()} is already over. Today is {datetime.now():%Y-%m-%d, %H:%M}.")
        parts = (d.year, d.month, d.day, d.hour * 3600 + d.minute * 60)
    # the date is put together from numbers: a date written as text would be read in the Mac's own language
    r = rows(bridge, '''set want to item 3 of argv
if want is "" then
set l to default list
else
if not (exists list want) then error "There is no list called " & want & "."
set l to list want
end if
set kind to item 4 of argv
if kind is not "none" then
set d to current date
set day of d to 1
set year of d to (item 5 of argv) as integer
set month of d to (item 6 of argv) as integer
set day of d to (item 7 of argv) as integer
set time of d to (item 8 of argv) as integer
end if
if kind is "time" then
set r to make new reminder at end of reminders of l with properties {name:item 1 of argv, due date:d, remind me date:d}
else if kind is "day" then
set r to make new reminder at end of reminders of l with properties {name:item 1 of argv, allday due date:d}
else
set r to make new reminder at end of reminders of l with properties {name:item 1 of argv}
end if
if (item 2 of argv) is not "" then set body of r to item 2 of argv
set out to name of r & fs & name of l & fs & id of r & rs''', title.strip(), notes.strip(), list_name.strip(), kind, *parts, launch=True)
    if not r:
        raise BridgeError("Reminders didn't confirm it.")
    return f"Added “{r[0][0]}” to {r[0][1]}{', due ' + due.strip() if kind != 'none' else ''}, id {r[0][2]}"


@bridge.tool(2)
def complete_reminder(reminder: str) -> str:
    """Tick off one open reminder, by its exact title or its id."""
    r = rows(bridge, '''set k to item 1 of argv
if k starts with "x-apple-reminder:" then
set r to reminder id k
else
set found to (reminders whose completed is false and name is k)
if (count of found) is 0 then error "There is no open reminder called " & k & "."
if (count of found) > 1 then error "More than one open reminder is called " & k & ". Use the id from open_reminders."
set r to item 1 of found
end if
set nm to name of r
set completed of r to true
set out to nm & rs''', reminder.strip(), launch=True, timeout=60)
    if not r:
        raise BridgeError("Reminders didn't confirm it.")
    return f"Done: {r[0][0]}"


SAMPLES = {"reminder_lists": {}, "open_reminders": {"list_name": "Home", "days": 1},
           "add_reminder": {"title": "Call grandma", "due": "2099-12-24 17:00", "notes": "after lunch"},
           "complete_reminder": {"reminder": "Call grandma"}}
