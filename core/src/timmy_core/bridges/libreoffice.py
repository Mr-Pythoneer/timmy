"""LibreOffice without a window, on a throwaway profile, so an open LibreOffice and its settings aren't touched.
That profile switches macros and active content off for good."""
import csv
import io
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("LibreOffice", "org.libreoffice.script", """
Works on document files (Word, Excel, PowerPoint, OpenDocument, RTF, CSV, text); it doesn't see what is open in a window.
read_document gives the text of a file. convert_document makes a new PDF, Word, Excel, CSV or text file from it.""")

_TEXT = (".docx", ".doc", ".odt", ".rtf", ".txt", ".docm", ".dotx", ".ott", ".fodt")
_SHEETS = (".xlsx", ".xls", ".ods", ".csv", ".tsv", ".xlsm", ".fods")
_SLIDES = (".pptx", ".ppt", ".odp", ".pptm", ".fodp")
_TO = {"pdf": _TEXT + _SHEETS + _SLIDES, "docx": _TEXT, "txt": _TEXT, "xlsx": _SHEETS, "csv": _SHEETS}
_UTF8_CSV = "csv:Text - txt - csv (StarCalc):44,34,76,1,,0,false,true,false,false,false"
_FILTER = {"pdf": "pdf", "docx": "docx", "txt": "txt:Text (encoded):UTF8", "xlsx": "xlsx", "csv": _UTF8_CSV, "fodp": "fodp"}

_SAFE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
</oor:items>
"""


def _convert(src: Path, kind: str, tmp: Path, options: str = "") -> list[Path]:
    """The new files, in tmp: one, or one per sheet if options asks for that."""
    user, out = tmp / "profile" / "user", tmp / "out"
    user.mkdir(parents=True)
    (user / "registrymodifications.xcu").write_text(_SAFE)
    said = run([bridge.path / "Contents/MacOS/soffice", f"-env:UserInstallation={(tmp / 'profile').as_uri()}", "--headless", "--norestore",
                "--nolockcheck", "--convert-to", _FILTER[kind] + options, "--outdir", out, src],
               timeout=55, ok=(0, 1), cwd=tmp)
    files = sorted(p for p in out.glob("*") if p.is_file()) if out.is_dir() else []
    if not files:
        why = " ".join(x for x in said.splitlines() if x.startswith("Error"))
        raise BridgeError(f"LibreOffice couldn't turn {src.name} into {kind}. {why[-300:]}")
    return files


def _slides(fodp: Path) -> str:
    draw, text = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}", "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    out = []
    for i, page in enumerate(ET.parse(fodp).getroot().iter(f"{draw}page"), 1):
        lines = ["".join(p.itertext()).strip() for p in page.iter() if p.tag in (f"{text}p", f"{text}h")]
        out.append(f"--- Slide {i}\n" + "\n".join(x for x in lines if x))
    return "\n".join(out)


@bridge.tool(0)
def read_document(file: str, start: int = 0) -> str:
    """The text of a document, spreadsheet or presentation. start: skip this many characters, to read on in a long one."""
    src = in_path(file, *_TEXT, *_SHEETS, *_SLIDES)
    ext = src.suffix.lower()
    with tempfile.TemporaryDirectory(prefix="timmy-office-") as tmp:
        if ext in _TEXT:
            text = _convert(src, "txt", Path(tmp))[0].read_text("utf-8-sig", errors="replace")
        elif ext in _SLIDES:
            text = _slides(_convert(src, "fodp", Path(tmp))[0])
        else:
            parts = []
            for f in _convert(src, "csv", Path(tmp), ",-1"):         # -1: every sheet, each in its own file
                rows = [r for r in csv.reader(io.StringIO(f.read_text("utf-8-sig", errors="replace"))) if any(r)]
                name = f.stem.removeprefix(f"{src.stem}-")
                parts.append(f"--- Sheet {name}\n" + "\n".join(" | ".join(r).rstrip(" |") for r in rows))
            text = "\n".join(parts)
    text = text.strip()
    at = max(0, int(start))
    part = text[at:at + 5000]
    more = f"\n[{len(text)} characters in all. Read on with start={at + 5000}.]" if len(text) > at + 5000 else ""
    return (part or "(no text there)") + more


@bridge.tool(1)
def convert_document(file: str, output: str, format: str = "pdf") -> str:
    """Make a new file from a document. format: pdf from anything, docx or txt from text, xlsx or csv from a spreadsheet (csv: first sheet)."""
    fmt = format.lower().lstrip(".")
    if fmt not in _TO:
        return f"format is one of: {', '.join(_TO)}."
    src = in_path(file, *_TO["pdf"])
    if src.suffix.lower() not in _TO[fmt]:
        return f"{src.name} can't become {fmt}. Files that can: {', '.join(_TO[fmt])}."
    out = out_path(output, f".{fmt}")
    with tempfile.TemporaryDirectory(prefix="timmy-office-") as tmp:
        shutil.move(_convert(src, fmt, Path(tmp))[0], out)
    return made(out)


def setup(ws: Path) -> None:
    (ws / "letter.docx").write_bytes(b"PK")


SAMPLES = {"read_document": {"file": "letter.docx"}, "convert_document": {"file": "letter.docx", "output": "letter", "format": "pdf"}}
