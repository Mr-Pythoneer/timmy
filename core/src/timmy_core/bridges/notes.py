"""Notes, through its AppleScript dictionary. Locked notes are never touched, and nothing can be deleted."""
import html

from ._rows import rows, when
from .lib import Bridge, BridgeError, limit

bridge = Bridge("Notes", "com.apple.Notes", about="""
search_notes looks in titles and texts, recent_notes lists what changed lately. read_note takes a title or an id.
new_note makes a note. A note that exists can't be changed from here. Locked notes stay closed.""")

_ITEM = '''set out to out & name of n & fs & (((modification date of n) as «class isot») as string)
set out to out & fs & id of n & fs
try
set out to out & name of container of n
end try
set out to out & rs'''
# sets n to the note with the title or id in item 1 of argv
_FIND = '''set k to item 1 of argv
if k starts with "x-coredata:" then
set n to note id k
else
set found to (notes whose password protected is false and name is k)
if (count of found) is 0 then set found to (notes whose password protected is false and name contains k)
if (count of found) is 0 then error "There is no open note called " & k & "."
set n to item 1 of found
end if
if password protected of n then error "That note is locked."
'''


def _lines(found: list[list[str]], nothing: str) -> str:
    found.sort(key=lambda r: r[1], reverse=True)
    return "\n".join(f"{r[0]} (in {r[3] or '?'}, changed {when(r[1])}), id {r[2]}" for r in found) or nothing


def _html(text: str) -> str:
    return "".join(f"<div>{html.escape(line, quote=False) or '<br>'}</div>" for line in text.strip("\n").split("\n"))


@bridge.tool(0)
def search_notes(text: str, count: int = 15) -> str:
    """Notes with text in the title or inside. Gives title, folder, date and id."""
    if not text.strip():
        raise BridgeError("Say what to look for.")
    return _lines(rows(bridge, '''set k to item 1 of argv
set found to (notes whose password protected is false and (name contains k or plaintext contains k))
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set n to item i of found
''' + _ITEM + '''
end repeat''', text.strip(), limit(count), launch=True, timeout=60), "No note with that.")


@bridge.tool(0)
def recent_notes(days: int = 7, count: int = 15) -> str:
    """Notes that changed in the last days."""
    return _lines(rows(bridge, '''set cutoff to (current date) - ((item 1 of argv) as integer) * days
set found to (notes whose password protected is false and modification date > cutoff)
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set n to item i of found
''' + _ITEM + '''
end repeat''', limit(days, 3650), limit(count), launch=True, timeout=60), "No note changed in that time.")


@bridge.tool(0)
def read_note(note: str) -> str:
    """The text of one note, by its title or id."""
    r = rows(bridge, _FIND + '''set out to name of n & fs & (((modification date of n) as «class isot») as string)
set out to out & fs & plaintext of n & rs''', note.strip(), launch=True)
    if not r:
        raise BridgeError("Notes gave no answer.")
    return f"{r[0][0]} (changed {when(r[0][1])})\n\n{r[0][2]}"


@bridge.tool(2)
def new_note(title: str, text: str = "", folder: str = "") -> str:
    """Make a new note. Without a folder it goes in the usual one."""
    if not title.strip():
        raise BridgeError("The note needs a title.")
    body = f"<div><h1>{html.escape(title.strip(), quote=False)}</h1></div>" + (_html(text) if text.strip() else "")
    r = rows(bridge, '''set f to item 2 of argv
if f is "" then
set n to make new note at default folder of default account with properties {body:item 1 of argv}
else
set hits to (folders whose name is f)
if (count of hits) is 0 then error "There is no folder called " & f & "."
set n to make new note at (item 1 of hits) with properties {body:item 1 of argv}
end if
set out to name of n & fs & id of n & rs''', body, folder.strip(), launch=True)
    if not r:
        raise BridgeError("Notes didn't confirm the new note.")
    return f"Made the note “{r[0][0]}”, id {r[0][1]}"


# There is no "add to a note": the dictionary can only replace a note's whole text as HTML, and that turns the ticks of a
# checklist into plain dots. A shopping list that loses its ticks is worse than a second note.
SAMPLES = {"search_notes": {"text": "recipe"}, "recent_notes": {}, "read_note": {"note": "Shopping"},
           "new_note": {"title": "Ideas", "text": "one\n\ntwo < three"}}
