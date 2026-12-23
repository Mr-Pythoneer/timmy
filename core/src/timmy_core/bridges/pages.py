"""Pages, through its AppleScript dictionary. Works on the document in front.

Pages is sandboxed: exporting into the workspace can make it ask for access to that folder, or refuse."""
from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("Pages", "com.apple.iWork.Pages", keep_open=True, about="""
documents says what is open. read_text and add_paragraph work on the document in front; open_file opens another one.
export makes a PDF or Word file in the workspace. Nothing here saves the document itself.""")

PART = 5000


@bridge.tool(0)
def documents() -> str:
    """The open documents, the one in front first, and whether they have unsaved changes."""
    return bridge.osa('''set out to ""
repeat with i from 1 to count of documents
set d to document i
set p to "not saved yet"
try
set p to POSIX path of (file of d as alias)
end try
set out to out & "- " & name of d & " (" & p & ")"
if modified of d then set out to out & ", unsaved changes"
set out to out & linefeed
end repeat
return out''') or "No document is open."


@bridge.tool(0)
def read_text(part: int = 1) -> str:
    """The text of the document in front. Long documents come in parts: part 1, 2, 3…"""
    text = bridge.osa('''if (count of documents) is 0 then error "No document is open."
set d to document 1
if not (document body of d) then error "This is a page layout document, it has no running text."
return (body text of d) as text''', timeout=60).replace("\r", "\n")
    parts = max(1, -(-len(text) // PART))
    n = max(1, min(int(part), parts))
    return (f"[part {n} of {parts}]\n" if parts > 1 else "") + (text[(n - 1) * PART:n * PART] or "The document is empty.")


@bridge.tool(1)
def open_file(path: str) -> str:
    """Open a document (.pages, .docx, .doc, .rtf or .txt) in Pages."""
    try:
        p = in_path(path, ".pages", ".docx", ".doc", ".rtf", ".txt")
    except BridgeError as e:
        try:
            p = in_path(path, ".pages", folder=True)        # some .pages documents are really folders
        except BridgeError:
            raise e from None
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    seen = bridge.osa('''repeat 32 times
if (exists document (item 1 of argv)) or (exists document (item 2 of argv)) then return "yes"
delay 0.25
end repeat
return "no"''', p.name, p.stem, launch=True)
    return f"{p.name} is open." if seen == "yes" else f"Asked Pages to open {p.name}, but it isn't in the list of open documents yet."


@bridge.tool(2)
def add_paragraph(text: str) -> str:
    """Add a paragraph at the end of the document in front. It isn't saved."""
    if not text.strip():
        raise BridgeError("There is no text to add.")
    name = bridge.osa('''if (count of documents) is 0 then error "No document is open."
set d to document 1
if not (document body of d) then error "This is a page layout document, it has no running text."
if ((body text of d) as text) is "" then
set body text of d to item 1 of argv
else
set c to (last character of body text of d) as text
set last character of body text of d to c & linefeed & item 1 of argv
end if
return name of d''', text.strip())
    return f"Added at the end of {name}. Not saved yet."


@bridge.tool(1)
def export(name: str, kind: str = "pdf") -> str:
    """Export the document in front to a new file in the workspace. kind is pdf or docx."""
    if kind not in ("pdf", "docx"):
        raise BridgeError("kind is pdf or docx.")
    p = out_path(name, "." + kind)
    try:
        bridge.osa('''if (count of documents) is 0 then error "No document is open."
set f to (item 1 of argv) as POSIX file
if item 2 of argv is "pdf" then
export document 1 to f as PDF
else
export document 1 to f as Microsoft Word
end if''', p, kind, timeout=90)
        return made(p)
    except BridgeError as e:
        hint = "" if "No document" in str(e) else " Pages may be asking on the screen for access to that folder: allow it there and try again."
        raise BridgeError(f"{e}{hint}") from None


def setup(ws) -> None:
    (ws / "letter.pages").write_bytes(b"PK")


SAMPLES = {"documents": {}, "read_text": {}, "open_file": {"path": "letter.pages"}, "add_paragraph": {"text": "One more thing."},
           "export": {"name": "letter", "kind": "docx"}}
