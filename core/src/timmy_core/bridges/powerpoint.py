"""Microsoft PowerPoint, through its AppleScript dictionary. Works on the presentation in front.

PowerPoint is sandboxed: saving into the workspace can make it ask for access to that folder, or refuse."""
from .lib import Bridge, BridgeError, in_path, made, out_path, run

ROW = "\x1e"
bridge = Bridge("Microsoft PowerPoint", "com.microsoft.Powerpoint", keep_open=True, about="""
slides lists the slides of the presentation in front, read_slide reads one with its notes, add_slide adds one at the end.
open_file opens another presentation, export_pdf makes a PDF in the workspace. Nothing here saves the presentation itself.""")


@bridge.tool(0)
def slides() -> str:
    """The slides of the presentation in front: number and first line of text."""
    raw = bridge.osa('''if (count of presentations) is 0 then error "No presentation is open."
set p to active presentation
set res to name of p
repeat with i from 1 to count of slides of p
set t to ""
repeat with k from 1 to count of shapes of slide i of p
set s to shape k of slide i of p
if has text frame of s then
if has text of text frame of s then
set t to content of text range of text frame of s
exit repeat
end if
end if
end repeat
set res to res & item 1 of argv & t
end repeat
return res''', ROW, timeout=60)
    name, *texts = raw.split(ROW)
    return f"{name}, {len(texts)} slides\n" + "\n".join(f"{i}. {(t.split() and t.strip().splitlines()[0][:120]) or '(no text)'}"
                                                         for i, t in enumerate(texts, 1))


@bridge.tool(0)
def read_slide(number: int) -> str:
    """All the text on one slide, and its speaker notes."""
    return bridge.osa('''if (count of presentations) is 0 then error "No presentation is open."
set p to active presentation
set n to (item 1 of argv) as integer
if n < 1 or n > (count of slides of p) then error "There are " & (count of slides of p) & " slides."
set res to "Slide " & n & linefeed
repeat with k from 1 to count of shapes of slide n of p
set s to shape k of slide n of p
if has text frame of s then
if has text of text frame of s then set res to res & (content of text range of text frame of s) & linefeed
end if
end repeat
set notesText to ""
try
set np to notes page of slide n of p
repeat with k from 1 to count of shapes of np
set s to shape k of np
if has text frame of s then
if has text of text frame of s then
set t to content of text range of text frame of s
if t is not (n as text) then set notesText to notesText & t & linefeed
end if
end if
end repeat
end try
if notesText is not "" then set res to res & "Notes:" & linefeed & notesText
return res''', int(number), timeout=60).replace("\r", "\n").replace("\x0b", "\n")


@bridge.tool(1)
def open_file(path: str) -> str:
    """Open a presentation (.pptx or .ppt) in PowerPoint."""
    p = in_path(path, ".pptx", ".ppt")                         # not .pptm: those carry macros
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    seen = bridge.osa('''repeat 32 times
repeat with i from 1 to count of presentations
if name of presentation i is item 1 of argv then return "yes"
end repeat
delay 0.25
end repeat
return "no"''', p.name, launch=True)
    return f"{p.name} is open." if seen == "yes" else f"Asked PowerPoint to open {p.name}, but it isn't in the list of open presentations yet."


@bridge.tool(2)
def add_slide(title: str, text: str = "") -> str:
    """Add a slide with a title and text at the end of the presentation in front. One line of text is one bullet. It isn't saved."""
    if not title.strip():
        raise BridgeError("The slide needs a title.")
    out = bridge.osa('''if (count of presentations) is 0 then error "No presentation is open."
set p to active presentation
if read only of p then error name of p & " is read-only."
make new slide at end of p with properties {layout:slide layout text slide}
set n to count of slides of p
set content of text range of text frame of shape 1 of slide n of p to item 1 of argv
if item 2 of argv is not "" then set content of text range of text frame of shape 2 of slide n of p to item 2 of argv
return "slide " & n & " to " & name of p''', title.strip(), text.strip().replace("\n", "\r"))
    return f"Added {out}. Not saved yet."


@bridge.tool(1)
def export_pdf(name: str) -> str:
    """Make a PDF of the presentation in front, as a new file in the workspace."""
    p = out_path(name, ".pdf")
    try:
        bridge.osa('''if (count of presentations) is 0 then error "No presentation is open."
set f to (item 1 of argv) as POSIX file
save active presentation in f as save as PDF''', p, timeout=120)
        return made(p)
    except BridgeError as e:
        hint = "" if "No presentation" in str(e) else " PowerPoint may be asking on the screen for access to that folder: allow it there and try again."
        raise BridgeError(f"{e}{hint}") from None


def setup(ws) -> None:
    (ws / "talk.pptx").write_bytes(b"PK")


SAMPLES = {"slides": {}, "read_slide": {"number": 1}, "open_file": {"path": "talk.pptx"},
           "add_slide": {"title": "Results", "text": "It works\nIt is fast"}, "export_pdf": {"name": "talk"}}
