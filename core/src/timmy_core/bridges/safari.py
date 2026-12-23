"""Safari, through its AppleScript dictionary. Tabs only: never the inside of a page.

The dictionary has nothing that tells a private window from an ordinary one, so tabs of private windows can show up here.
"""
from ._shared import web_address, words_for_tab
from .lib import Bridge

bridge = Bridge("Safari", "com.apple.Safari", keep_open=True, about="""
To open a site in Safari: open_page, right away (browser_open is Timmy's own browser, not Safari).
tabs lists the open tabs (title and address); give it a text to find one. current_tab is the one in front.
switch_tab and close_tab find the tab by a piece of its title or address.
Tabs of private windows may be listed too, Safari doesn't say which they are. It can't read what is on a page.""")

CELL, ROW = "\x1f", "\x1e"


@bridge.tool(1)
def open_page(url: str) -> str:
    """Open a website in this browser, in a new tab. url like https://example.com"""
    url = web_address(url)
    bridge.osa('''set u to item 1 of argv
set w to missing value
repeat with i from 1 to count of windows
try
if (count of tabs of window i) > 0 then
set w to window i
exit repeat
end if
end try
end repeat
if w is missing value then
make new document with properties {URL:u}
else
tell w to set current tab to (make new tab with properties {URL:u})
set index of w to 1
end if
activate''', url, launch=True)
    return f"Opened {url} in a new tab."


@bridge.tool(0)
def tabs(text: str = "") -> str:
    """The open tabs, title and address. With text: only the tabs that have it in their title or address."""
    raw = bridge.osa('''set out to ""
repeat with i from 1 to count of windows
set w to window i
set ts to {}
set us to {}
try
set ts to name of tabs of w
set us to URL of tabs of w
end try
repeat with k from 1 to count of ts
set out to out & item k of ts & item 1 of argv & item k of us & item 2 of argv
end repeat
end repeat
return out''', CELL, ROW)
    all_ = [r.partition(CELL)[::2] for r in raw.split(ROW) if CELL in r]
    want = str(text).strip().casefold()
    hits = [(t, u) for t, u in all_ if want in t.casefold() or want in u.casefold()]
    lines = [f"- {t[:100]} — {'(no address)' if u == 'missing value' else u[:140]}" for t, u in hits]
    return f"{len(hits)} of {len(all_)} tabs:\n" + "\n".join(lines) if hits else "No tab like that is open."


@bridge.tool(0)
def current_tab() -> str:
    """Title and address of the tab in front."""
    return bridge.osa('''if (count of windows) is 0 then error "No window is open."
set w to window 1
set t to current tab of w
return name of t & linefeed & URL of t''')


@bridge.tool(1)
def switch_tab(text: str) -> str:
    """Show the first tab that has text in its title or address."""
    return "Now showing: " + bridge.osa('''set q to item 1 of argv
repeat with i from 1 to count of windows
set w to window i
set ts to {}
set us to {}
try
set ts to name of tabs of w
set us to URL of tabs of w
end try
repeat with k from 1 to count of ts
if ((item k of ts) as text) contains q or ((item k of us) as text) contains q then
set current tab of w to tab k of w
set index of w to 1
activate
return item k of ts
end if
end repeat
end repeat
error "No open tab has that in its title or address."''', words_for_tab(text))


@bridge.tool(2)
def close_tab(text: str) -> str:
    """Close the one tab that has text in its title or address. If several match, nothing is closed."""
    return "Closed: " + bridge.osa('''set q to item 1 of argv
set hits to 0
repeat with i from 1 to count of windows
set w to window i
set ts to {}
set us to {}
try
set ts to name of tabs of w
set us to URL of tabs of w
end try
repeat with k from 1 to count of ts
if ((item k of ts) as text) contains q or ((item k of us) as text) contains q then
set hits to hits + 1
set hitWindow to w
set hitIndex to k
set hitTitle to (item k of ts) as text
end if
end repeat
end repeat
if hits is 0 then error "No open tab has that in its title or address."
if hits > 1 then error (hits as text) & " tabs match that. Give more of the title or address."
close tab hitIndex of hitWindow
return hitTitle''', words_for_tab(text))


SAMPLES = {"tabs": {"text": "news"}, "current_tab": {}, "open_page": {"url": "https://example.com/"}, "switch_tab": {"text": "example"},
           "close_tab": {"text": "example"}}
