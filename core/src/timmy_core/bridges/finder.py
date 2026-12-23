"""Finder, through its AppleScript dictionary: what the user is looking at. Nothing is moved, renamed or deleted."""
import plistlib
import re
from pathlib import Path

from ._rows import num, rows, when
from .lib import Bridge, BridgeError, in_path, limit, run

bridge = Bridge("Finder", "com.apple.finder", keep_open=True, about="""
selection and front_folder say what the user has in front of them ("this file", "this folder"). reveal shows a file or folder
in a window. file_info reads tags, comment, size and dates; tagged_files finds everything with a tag.""")


def _any(path: str) -> Path:
    try:
        return in_path(path)
    except BridgeError as e:
        if "protected" in str(e):
            raise
    try:
        return in_path(path, folder=True)
    except BridgeError as e:
        raise BridgeError(str(e).replace("no folder", "no file or folder")) from None


@bridge.tool(0)
def selection() -> str:
    """The full paths of the files and folders selected in Finder."""
    got = rows(bridge, '''set found to selection
repeat with i from 1 to count of found
if i > 50 then exit repeat
set out to out & POSIX path of ((item i of found) as alias) & rs
end repeat
if (count of found) > 50 then set out to out & "… and " & ((count of found) - 50) & " more" & rs''')
    return "\n".join(r[0] for r in got) or "Nothing is selected in Finder."


@bridge.tool(0)
def front_folder() -> str:
    """The folder shown in the front Finder window: its path and what's in it."""
    got = rows(bridge, '''if (count of Finder windows) > 0 then
set f to target of Finder window 1
set p to ""
try
set p to POSIX path of (f as alias)
end try
if p is "" then error "The front window doesn't show a normal folder."
set out to p & rs
set AppleScript's text item delimiters to rs
set out to out & ((name of items of f) as text)
end if''')
    if not got:
        return "No Finder window is open."
    in_path(got[0][0], folder=True)         # a protected folder isn't listed
    names = [r[0] for r in got[1:]]
    more = f"\n… and {len(names) - 60} more" if len(names) > 60 else ""
    return f"{got[0][0]} ({len(names)} items)\n" + "\n".join(names[:60]) + more


@bridge.tool(1)
def reveal(path: str) -> str:
    """Show a file or folder in a Finder window, selected."""
    p = _any(path)
    bridge.osa('''reveal ((POSIX file (item 1 of argv)) as alias)
activate''', p, launch=True)
    return f"Finder shows {p}."


@bridge.tool(0)
def file_info(path: str) -> str:
    """Tags, Finder comment, kind, size and dates of a file or folder."""
    p = _any(path)
    tags = _tags(p)
    r = rows(bridge, '''set f to item ((POSIX file (item 1 of argv)) as alias)
set out to kind of f & fs & size of f & fs & (((creation date of f) as «class isot») as string)
set out to out & fs & (((modification date of f) as «class isot») as string)
set out to out & fs & comment of f & rs''', p, launch=True)
    if not r:
        raise BridgeError("Finder gave no answer.")
    kind, size, made_on, changed, comment = r[0]
    return (f"{p}\nKind: {kind}\nSize: {f'{int(num(size)):,} bytes' if size else 'not worked out by Finder'}\nMade: {when(made_on)}\n"
            f"Changed: {when(changed)}\nTags: {', '.join(tags) or 'none'}\nComment: {comment or 'none'}")


def _tags(p: Path) -> list[str]:
    """Not in Finder's dictionary; they're kept with the file as a small property list."""
    raw = run(["/usr/bin/xattr", "-px", "com.apple.metadata:_kMDItemUserTags", p], ok=(0, 1), timeout=10)
    try:
        return [str(t).split("\n")[0] for t in plistlib.loads(bytes.fromhex(raw))]
    except Exception:
        return []                   # no tags: xattr says so in words instead


@bridge.tool(0)
def tagged_files(tag: str, count: int = 30) -> str:
    """Files and folders that have this Finder tag, for example Red or School."""
    t = tag.strip()
    if not t or re.search(r'["\\*\n]', t):
        raise BridgeError("tag is the name of one Finder tag.")
    out, n = [], limit(count)
    for line in run(["/usr/bin/mdfind", f'kMDItemUserTags == "{t}"c'], timeout=20).splitlines():
        if len(out) >= n:
            out.append("… and more")
            break
        try:
            out.append(str(_any(line)))
        except BridgeError:
            continue                # protected, or gone
    return "\n".join(out) or f"Nothing has the tag {t}."


def setup(ws):
    (ws / "report.txt").write_text("hello")


SAMPLES = {"selection": {}, "front_folder": {}, "reveal": {"path": "report.txt"}, "file_info": {"path": "report.txt"},
           "tagged_files": {"tag": "School"}}
