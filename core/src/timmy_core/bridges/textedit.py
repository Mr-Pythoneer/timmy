"""TextEdit, through its AppleScript dictionary. Open documents are read, never changed: setting their text would throw away
the formatting, and saving would write over the user's file."""
from ._rows import rows
from .lib import Bridge, BridgeError, in_path

bridge = Bridge("TextEdit", "com.apple.TextEdit", keep_open=True, about="""
whats_open lists the open documents and read_document reads one, also text that isn't saved yet.
open_file shows a file in TextEdit. new_document opens a fresh window with text in it for the user to keep or close.""")


@bridge.tool(0)
def whats_open() -> str:
    """The open documents, front one first: name, where the file is, and whether it has unsaved changes."""
    return "\n".join(f"{name}: {path or 'not saved yet'}{', unsaved changes' if path and changed == 'true' else ''}"
                     for name, changed, path in rows(bridge, '''repeat with i from 1 to count of documents
if i > 40 then exit repeat
set d to document i
set out to out & name of d & fs & modified of d & fs
try
if path of d is not missing value then set out to out & path of d
end try
set out to out & rs
end repeat''')) or "Nothing is open in TextEdit."


@bridge.tool(0)
def read_document(name: str = "") -> str:
    """The text of an open document, by name. Without a name: the front one."""
    r = rows(bridge, '''if (count of documents) is 0 then error "Nothing is open in TextEdit."
if (item 1 of argv) is "" then
set d to document 1
else
set hits to (documents whose name contains (item 1 of argv))
if (count of hits) is 0 then error "No open document is called " & (item 1 of argv) & "."
set d to item 1 of hits
end if
set out to name of d & fs
try
if path of d is not missing value then set out to out & path of d
end try
set out to out & fs & (text of d) & rs''', name.strip())
    if not r or len(r[0]) < 3:
        raise BridgeError("TextEdit gave no answer.")
    if r[0][1]:
        in_path(r[0][1])            # a protected file stays protected, also when it's open
    return f"{r[0][0]}\n\n{r[0][2]}"


@bridge.tool(1)
def open_file(path: str) -> str:
    """Open a text file (txt, rtf, md, csv, html, doc, docx, odt …) in TextEdit."""
    p = in_path(path, ".txt", ".rtf", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".html", ".htm", ".doc", ".docx", ".odt")
    bridge.osa('''open ((POSIX file (item 1 of argv)) as alias)
activate''', p, launch=True)
    return f"{p.name} is open in TextEdit."


@bridge.tool(1)
def new_document(text: str = "") -> str:
    """Open a new window with this text. Nothing is saved; the user decides."""
    bridge.osa('''make new document with properties {text:item 1 of argv}
activate''', text, launch=True)
    return "A new document is open in TextEdit. It isn't saved yet."


def setup(ws):
    (ws / "list.txt").write_text("one\ntwo\n")


SAMPLES = {"whats_open": {}, "read_document": {"name": "list"}, "open_file": {"path": "list.txt"}, "new_document": {"text": "Dear Anna,\n"}}
