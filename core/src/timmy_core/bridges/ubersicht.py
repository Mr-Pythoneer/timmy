"""Übersicht (widgets on the desktop), through its AppleScript dictionary."""
from pathlib import Path

from .lib import Bridge

bridge = Bridge("Übersicht", "tracesOf.Uebersicht", keep_open=True, about="""
Widgets on the desktop. widgets lists them, show_widget and hide_widget take a name from that list (a part of it is
enough), refresh loads one or all again. New widgets are files the user puts in the widgets folder.""")

_FOLDER = Path("~/Library/Application Support/Übersicht/widgets")
_FIND = '''set want to item 1 of argv
set w to missing value
repeat with i from 1 to count of widgets
if id of widget i is want then set w to widget i
end repeat
if w is missing value then
repeat with i from 1 to count of widgets
if id of widget i contains want then
if w is not missing value then error "More than one widget fits " & want & "."
set w to widget i
end if
end repeat
end if
if w is missing value then error "There is no widget called " & want & "."
'''


@bridge.tool(0)
def widgets() -> str:
    """The widgets and whether each one is shown or hidden."""
    if not bridge.running():
        d = _FOLDER.expanduser()
        files = sorted(p.name for p in d.iterdir() if not p.name.startswith(".")) if d.is_dir() else []
        return "Übersicht isn't open. " + (f"In its widgets folder: {', '.join(files)}" if files else "Its widgets folder is empty.")
    return bridge.osa('''set out to ""
repeat with i from 1 to count of widgets
set w to widget i
if hidden of w then
set out to out & (id of w) & ": hidden" & linefeed
else
set out to out & (id of w) & ": shown" & linefeed
end if
end repeat
return out''') or "There are no widgets."


@bridge.tool(1)
def show_widget(name: str) -> str:
    """Show a hidden widget."""
    return bridge.osa(_FIND + '''set hidden of w to false
return (id of w) & " is shown."''', name.strip())


@bridge.tool(1)
def hide_widget(name: str) -> str:
    """Hide a widget. It isn't removed; show_widget brings it back."""
    return bridge.osa(_FIND + '''set hidden of w to true
return (id of w) & " is hidden."''', name.strip())


@bridge.tool(1)
def refresh(name: str = "") -> str:
    """Load one widget again, or all of them without a name."""
    if not name.strip():
        bridge.osa("refresh")
        return "All widgets are loading again."
    return bridge.osa(_FIND + '''refresh w
return (id of w) & " is loading again."''', name.strip())


SAMPLES = {"widgets": {}, "show_widget": {"name": "clock"}, "hide_widget": {"name": "clock"}, "refresh": {"name": "clock"}}
