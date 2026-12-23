"""Microsoft Word, through its AppleScript dictionary. Works on the document in front.

Word is sandboxed: saving into the workspace can make it ask for access to that folder, or refuse."""
from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("Microsoft Word", "com.microsoft.Word", keep_open=True, about="""
documents says what is open. read_text and add_paragraph work on the document in front; open_file opens another one.
export_pdf makes a PDF in the workspace. Nothing here saves the document itself.""")

PART = 5000


@bridge.tool(0)
def documents() -> str:
    """The open documents, which one is in front, and whether they have unsaved changes."""
    return bridge.osa('''if (count of documents) is 0 then return ""
set out to "In front: " & name of active document & linefeed
repeat with i from 1 to count of documents
set d to document i
set out to out & "- " & name of d & " (" & posix full name of d & ")"
if not (saved of d) then set out to out & ", unsaved changes"
set out to out & linefeed
end repeat
return out''') or "No document is open."


@bridge.tool(0)
def read_text(part: int = 1) -> str:
    """The text of the document in front. Long documents come in parts: part 1, 2, 3…"""
    text = bridge.osa('''if (count of documents) is 0 then error "No document is open."
return content of text object of active document''', timeout=60)
    for a, b in (("\r\x07", " | "), ("\x07", " | "), ("\n\x07", " | "), ("\r", "\n"), ("\x0b", "\n"), ("\x0c", "\n")):
        text = text.replace(a, b)            # Word's marks for table cells, line breaks and page breaks
    parts = max(1, -(-len(text) // PART))
    n = max(1, min(int(part), parts))
    return (f"[part {n} of {parts}]\n" if parts > 1 else "") + (text[(n - 1) * PART:n * PART].strip() or "The document is empty.")


@bridge.tool(1)
def open_file(path: str) -> str:
    """Open a document (.docx, .doc, .rtf or .txt) in Word."""
    p = in_path(path, ".docx", ".doc", ".rtf", ".txt")         # not .docm: those carry macros
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    seen = bridge.osa('''repeat 32 times
repeat with i from 1 to count of documents
if name of document i is item 1 of argv then return "yes"
end repeat
delay 0.25
end repeat
return "no"''', p.name, launch=True)
    return f"{p.name} is open." if seen == "yes" else f"Asked Word to open {p.name}, but it isn't in the list of open documents yet."


@bridge.tool(2)
def add_paragraph(text: str) -> str:
    """Add a paragraph at the end of the document in front. It isn't saved."""
    if not text.strip():
        raise BridgeError("There is no text to add.")
    name = bridge.osa('''if (count of documents) is 0 then error "No document is open."
set d to active document
if read only of d then error name of d & " is read-only."
insert text (return & item 1 of argv) at end of text object of d
return name of d''', text.strip().replace("\n", "\r"))
    return f"Added at the end of {name}. Not saved yet."


@bridge.tool(1)
def export_pdf(name: str) -> str:
    """Make a PDF of the document in front, as a new file in the workspace."""
    p = out_path(name, ".pdf")
    try:
        bridge.osa('''if (count of documents) is 0 then error "No document is open."
save as active document file name (item 1 of argv) file format format PDF without add to recent files''', p, timeout=90)
        return made(p)
    except BridgeError as e:
        hint = "" if "No document" in str(e) else " Word may be asking on the screen for access to that folder: allow it there and try again."
        raise BridgeError(f"{e}{hint}") from None


def setup(ws) -> None:
    (ws / "letter.docx").write_bytes(b"PK")


SAMPLES = {"documents": {}, "read_text": {"part": 1}, "open_file": {"path": "letter.docx"}, "add_paragraph": {"text": "One more thing."},
           "export_pdf": {"name": "letter"}}
