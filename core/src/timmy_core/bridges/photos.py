"""Photos, through its AppleScript dictionary. Nothing in the library is changed or deleted."""
import re
from datetime import datetime

from ._rows import rows, when
from .lib import Bridge, BridgeError, limit, out_path

bridge = Bridge("Photos", "com.apple.Photos", about="""
search_photos finds pictures the way Photos' own search does (places, people, things, dates). Every result has an id.
Give those ids to export_photos to get copies as files in the workspace, or one id to show_photo.""")

_ITEM = '''set out to out & id of p & fs & filename of p & fs
try
set out to out & (((date of p) as «class isot») as string)
end try
try
if name of p is not missing value then set out to out & fs & name of p
end try
set out to out & rs'''


def _lines(found: list[list[str]], nothing: str) -> str:
    out = []
    for r in found:
        title = f" “{r[3]}”" if len(r) > 3 and r[3] else ""
        out.append(f"{r[1]}{title}, {when(r[2]) or 'no date'}, id {r[0]}")
    return "\n".join(out) or nothing


def _ids(ids: str) -> list[str]:
    out = [x for x in re.split(r"[,\s]+", ids.strip()) if x]
    if not out or not all(re.fullmatch(r"[\w\-/]{8,80}", x) for x in out):
        raise BridgeError("ids are the ones from search_photos, album_photos or selected_photos, with commas between them.")
    return list(dict.fromkeys(out))[:50]


@bridge.tool(0)
def albums() -> str:
    """The names of the albums."""
    return bridge.osa('''set AppleScript's text item delimiters to linefeed
return (name of albums) as text''', launch=True) or "There are no albums."


@bridge.tool(0)
def search_photos(text: str, count: int = 15) -> str:
    """Find photos and videos, for example: beach, dog, Paris, December 2025. Gives file name, date and id."""
    return _lines(rows(bridge, '''set found to search for (item 1 of argv)
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set p to item i of found
''' + _ITEM + '''
end repeat''', text, limit(count), launch=True, timeout=60), "Photos found nothing for that.")


@bridge.tool(0)
def album_photos(album: str, count: int = 15) -> str:
    """The photos in one album, by the album's name. "Favorites" works too."""
    return _lines(rows(bridge, '''set n to item 1 of argv
if n is "Favorites" then
set a to favorites album
else
set hits to (albums whose name is n)
if (count of hits) is 0 then error "There is no album called " & n & "."
set a to item 1 of hits
end if
set total to count of media items of a
repeat with i from 1 to total
if i > ((item 2 of argv) as integer) then exit repeat
set p to media item i of a
''' + _ITEM + '''
end repeat''', album.strip(), limit(count), launch=True, timeout=60), "That album is empty.")


@bridge.tool(0)
def selected_photos() -> str:
    """The photos the user has selected in Photos right now."""
    return _lines(rows(bridge, '''set found to selection
repeat with i from 1 to count of found
if i > 50 then exit repeat
set p to item i of found
''' + _ITEM + '''
end repeat'''), "Nothing is selected in Photos.")


@bridge.tool(1)
def show_photo(id: str) -> str:
    """Show one photo in the Photos window, by its id."""
    bridge.osa('''spotlight media item id (item 1 of argv)
activate''', _ids(id)[0], launch=True)
    return "Photos shows it."


@bridge.tool(1)
def export_photos(ids: str, folder: str = "", originals: bool = False) -> str:
    """Copy photos into a new folder in the workspace. ids: one or more, with commas between. originals: the untouched
    files instead of JPEGs."""
    chosen = _ids(ids)
    to = out_path(folder.strip() or f"photos-{datetime.now():%Y%m%d-%H%M%S}", "")
    to.mkdir()
    try:
        bridge.osa('''set AppleScript's text item delimiters to ","
set wanted to text items of (item 1 of argv)
set AppleScript's text item delimiters to ""
set chosen to {}
repeat with x in wanted
set end of chosen to media item id (contents of x)
end repeat
with timeout of 280 seconds
export chosen to ((POSIX file (item 2 of argv)) as alias) using originals ((item 3 of argv) is "yes")
end timeout''', ",".join(chosen), to, "yes" if originals else "no", launch=True, timeout=290)
        files = sorted(p for p in to.iterdir() if p.is_file() and p.stat().st_size)
        if not files:
            raise BridgeError("Photos exported nothing.")
    except BridgeError:
        if not any(to.iterdir()):
            to.rmdir()
        raise
    return f"{len(files)} files from {len(chosen)} photos in {to}:\n" + "\n".join(f"{p.name} ({p.stat().st_size:,} bytes)" for p in files)


SAMPLES = {"albums": {}, "search_photos": {"text": "beach"}, "album_photos": {"album": "Holiday"}, "selected_photos": {},
           "show_photo": {"id": "0A1B2C3D-0000-1111-2222-333344445555/L0/001"},
           "export_photos": {"ids": "0A1B2C3D-0000-1111-2222-333344445555/L0/001, 1A1B2C3D-0000-1111-2222-333344445555/L0/001",
                             "folder": "beach", "originals": True}}
