"""Preview, through its AppleScript dictionary, which knows documents but not what is in them."""
from .lib import Bridge, BridgeError, in_path, run

bridge = Bridge("Preview", "com.apple.Preview", keep_open=True, about="""
Shows PDFs and pictures to the user. open_file shows one, documents says what is open, close_document closes one.
It can't read what is in a file.""")


@bridge.tool(0)
def documents() -> str:
    """The files open in Preview, with where they are."""
    return bridge.osa('''set out to ""
repeat with i from 1 to count of documents
set d to document i
set out to out & "- " & name of d & " (" & path of d & ")"
if modified of d then set out to out & ", unsaved changes"
set out to out & linefeed
end repeat
return out''') or "Nothing is open in Preview."


@bridge.tool(1)
def open_file(path: str) -> str:
    """Show a PDF or a picture in Preview."""
    p = in_path(path, ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".heic", ".bmp", ".webp")
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    seen = bridge.osa('''repeat 32 times
repeat with i from 1 to count of documents
if path of document i is item 1 of argv then return "yes"
end repeat
delay 0.25
end repeat
return "no"''', p, launch=True)
    return f"{p.name} is open in Preview." if seen == "yes" else f"Asked Preview to open {p.name}, but it isn't in the list of open files yet."


@bridge.tool(2)
def close_document(name: str) -> str:
    """Close the one open file with this name. A file with unsaved changes stays open."""
    if not name.strip():
        raise BridgeError("Say which file to close.")
    return "Closed " + bridge.osa('''set hits to 0
repeat with i from 1 to count of documents
if name of document i is item 1 of argv then
set hits to hits + 1
set hit to i
end if
end repeat
if hits is 0 then error "No open file has that name."
if hits > 1 then error "Several open files have that name, so none was closed."
if modified of document hit then error "It has unsaved changes, so it stays open."
close document hit saving no
return item 1 of argv''', name.strip())


def setup(ws) -> None:
    (ws / "scan.pdf").write_bytes(b"%PDF-1.4\n")


SAMPLES = {"documents": {}, "open_file": {"path": "scan.pdf"}, "close_document": {"name": "scan.pdf"}}
