"""One generated skill drawer per installed app ("app drawers").

`timmy-core apps refresh` (and TimmySession on start, when the app list changed) scans /Applications,
/System/Applications (+ Utilities) and ~/Applications and writes ``<paths.home>/app-drawers/app-<slug>/SKILL.md``.
Each drawer is built from the app's own metadata: bundle id and version (Info.plist), its AppleScript
dictionary (`sdef`, suite and command names only), URL schemes, a command-line tool if one ships inside the
app, plus hand-written notes for apps where they matter (CURATED). Drawers are ``listed: false``: they stay out
of the prompt catalog (one line says they exist) and are found with find_tools or opened by name.

Only identifiers are copied out of third-party metadata (names matching a strict pattern), never free text,
so an app can't put instructions into Timmy's drawer.
"""
from __future__ import annotations

import json
import os
import plistlib
import re
import hashlib
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

APP_DIRS = [Path("/Applications"), Path("/System/Applications"), Path("/System/Applications/Utilities"),
            Path("~/Applications").expanduser()]
FINDER = Path("/System/Library/CoreServices/Finder.app")       # the one app people use that lives with the system's own parts
_IDENT = re.compile(r"^[A-Za-zÀ-ɏ][A-Za-z0-9À-ɏ ._+&'-]{0,48}$")        # À-ɏ: Latin letters with accents (Übersicht)
_SKIP_SUITES = {"Standard Suite", "Text Suite", "Type Definitions", "Type Names", "Required Suite",
                "Miscellaneous Standards", "Internet suite", "Microsoft Office Suite"}

# Command-line tools that ship inside an app (relative to the .app), and how to call them.
CLI: dict[str, tuple[str, str]] = {
    "Visual Studio Code": ("Contents/Resources/app/bin/code", 'code <file-or-folder> (opens it), code --diff a b'),
    "Blender": ("Contents/MacOS/Blender", "Blender -b file.blend --python-expr '…' (background, no window)"),
    "OpenSCAD": ("Contents/MacOS/OpenSCAD", "OpenSCAD -o out.stl in.scad (render without the window)"),
    "LibreOffice": ("Contents/MacOS/soffice", "soffice --headless --convert-to pdf file.docx (converts files)"),
    "Xcode": ("", "xcodebuild / xcrun (already on PATH)"),
    "PyCharm": ("Contents/MacOS/pycharm", "pycharm <folder> (opens a project)"),
    "Arduino IDE": ("", "arduino-cli if installed; the IDE itself is GUI-only"),
    "kitty": ("Contents/MacOS/kitty", "kitty @ … remote control only if enabled in kitty.conf"),
    "LM Studio": ("", "lms (CLI) if installed: lms ls, lms load <model>"),
    "darktable": ("Contents/MacOS/darktable-cli", "darktable-cli in.raw out.jpg (export without the window)"),
}

# Hand-written notes. Keep each short. "SENSITIVE" ones are deliberately restrictive.
CURATED: dict[str, str] = {
    "Finder": "Prefer fs_* tools for files. Finder AppleScript: `tell application \"Finder\" to reveal POSIX file \"/path\"`; "
              "selection: `get selection as alias list`. Never empty the Trash (always asks).",
    "Safari": "Timmy browses with its own browser (browser_* tools), not Safari. Read only: "
              "`tell application \"Safari\" to get URL of current tab of front window`. Never read cookies or saved passwords.",
    "Google Chrome": "Use Timmy's own browser for web tasks. Read only: `tell application \"Google Chrome\" to get URL of active tab of front window`.",
    "Arc": "Use Timmy's own browser for web tasks. Arc is scriptable: `tell application \"Arc\" to get URL of active tab of front window`.",
    "Zen": "Firefox-based; no useful AppleScript. Use Timmy's own browser for web tasks; open a link in Zen with `open -a Zen <url>`.",
    "Microsoft Word": "Read text: `tell application \"Microsoft Word\" to get content of text object of active document`. "
                      "New doc: `make new document`; save: `save as active document file name \"/path.docx\"`. Or edit .docx files directly.",
    "Microsoft Excel": "Read a cell: `tell application \"Microsoft Excel\" to get value of range \"A1\" of active sheet`; "
                       "set: `set value of range \"B2\" of active sheet to 42`. Formulas: `formula of range`.",
    "Microsoft PowerPoint": "Slides: `tell application \"Microsoft PowerPoint\" to count slides of active presentation`; "
                            "export PDF via `save active presentation in \"/path.pdf\" as save as PDF`.",
    "Microsoft Outlook": "Reading mail is fine (`get subject of messages of inbox`). Sending or replying is Tier 3: the user is always asked.",
    "Microsoft Teams": "No AppleScript. Use the UI (ui_tree). Posting a message is outward-facing: the user is always asked.",
    "Microsoft OneNote": "No AppleScript. Use the UI (ui_tree) to read; typing into a page with input_type.",
    "Mail": "See the mail-read drawer for reading. Sending is Tier 3: the user is always asked, with the exact text.",
    "Messages": "See the messages drawer: look the person up in Contacts, then send (always asks).",
    "Calendar": "See the calendar drawer: calendar_events reads events (never AppleScript); it can also add one.",
    "Reminders": "See the reminders drawer.",
    "Notes": "See the apple-notes drawer.",
    "Music": "Playback: `tell application \"Music\" to play` / pause / next track / `get name of current track`; "
             "volume: `set sound volume to 40`. Play a playlist: `play playlist \"Name\"`.",
    "Spotify": "`tell application \"Spotify\" to playpause` / next track / `get name of current track`.",
    "Photos": "Read albums: `tell application \"Photos\" to get name of albums`. Never delete photos (always asks).",
    "Preview": "Open: `open -a Preview file.pdf`. For reading PDFs, prefer fs_read / pdftotext via run_shell.",
    "Terminal": "Timmy runs commands itself with run_shell; don't type into Terminal. `do script` would run in the user's session.",
    "iTerm": "Timmy runs commands itself with run_shell; don't type into iTerm.",
    "System Settings": "SENSITIVE: changing settings is Tier 3 (always asks, with a click). Open a pane: "
                       "`open \"x-apple.systempreferences:com.apple.preference.security\"`. Never change security or privacy settings.",
    "Shortcuts": "See the shortcuts drawer (shortcuts_run).",
    "Discord": "No AppleScript. Open a channel link with `open \"discord://…\"`. Read with ui_tree; posting is outward-facing (always asks).",
    "zoom.us": "Join a meeting: `open \"zoommtg://zoom.us/join?confno=<id>\"`. Mute toggle: input_key cmd+shift+a with Zoom in front.",
    "VooV Meeting": "No AppleScript. Use the UI (ui_tree). Joining or starting a meeting is outward-facing: ask first.",
    "Blender": "Prefer scripting: Blender -b file.blend --python script.py. The Blender MCP may also be available to the user.",
    "Bitwarden": "SENSITIVE: password manager. Timmy may only open or close it. Never read, copy, search or fill anything from it.",
    "Little Snitch": "SENSITIVE: firewall. Timmy may open it to show the user; never change rules or settings.",
    "ProtonVPN": "SENSITIVE: VPN. Connecting or disconnecting changes network security settings: ask first.",
    "Self Service": "School-managed installer. Installing anything is Tier 3: ask first.",
    "Exam.net": "SENSITIVE: exam app. Timmy may only open it. Never read, answer or interact with anything inside it.",
    "NWEA Secure Testing Browser": "SENSITIVE: test app. Timmy may only open it. Never read, answer or interact with anything inside it.",
    "Steam": "Launch a game: `open \"steam://rungameid/<id>\"`. Purchases are always asked.",
    "Roblox": "Open only. Timmy doesn't play games for the user.",
    "Xcode": "Build from the shell: xcodebuild -scheme <S> build. Xcode's AppleScript can open projects and run actions.",
    "Visual Studio Code": "Open files or folders with the code CLI. Edit files with fs_* tools rather than typing into the editor.",
    "Claude": "Timmy doesn't drive other assistants. Open only.",
    "LM Studio": "Local model app. Timmy has its own models; open only unless asked.",
    "Trilium Notes": "No AppleScript. Read with ui_tree; the user's class recorder also writes here.",
    "Anki": "No AppleScript. Use the UI (ui_tree, ui_act). Reviewing cards is for the user.",
    "Activity Monitor": "Prefer system_info / run_shell `ps` and `top -l 1` to read load. Quitting other apps' processes asks first.",
    "App Store": "Installing or buying anything is Tier 3: always asks.",
    "Passwords": "SENSITIVE: never open items, read, copy or fill passwords.",
    "Keychain Access": "SENSITIVE: never open items, read, copy or fill anything.",
}
SENSITIVE = {k for k, v in CURATED.items() if v.startswith("SENSITIVE")}


@dataclass
class AppInfo:
    name: str
    path: Path
    bundle_id: str = ""
    version: str = ""
    category: str = ""
    schemes: list[str] = field(default_factory=list)
    suites: list[tuple[str, list[str]]] = field(default_factory=list)   # (suite, commands)
    scriptable: bool = False
    cli: str = ""


def slug(name: str) -> str:
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))      # Ü -> U
    s = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")
    return ("app-" + s)[:64].rstrip("-")


def _ident(x: Any) -> str | None:
    x = unicodedata.normalize("NFC", str(x or "")).strip()       # the disk may store Ü as U and two dots
    return x if _IDENT.match(x) else None


def _plist(app: Path) -> dict:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as f:
            return plistlib.load(f)
    except Exception:
        return {}


def _sdef_file(app: Path, pl: dict) -> Path | None:
    """The app's scripting dictionary file, if it ships one."""
    res = app / "Contents" / "Resources"
    named = str(pl.get("OSAScriptingDefinition") or "")
    if named and "/" not in named:
        for f in (res / named, res / f"{named}.sdef"):
            if f.is_file():
                return f
    return next(iter(sorted(res.glob("*.sdef"))), None)


def _sdef(f: Path) -> list[tuple[str, list[str]]]:
    """Read the dictionary FILE. Never run the `sdef` tool here: for a scriptable app without a dictionary file it
    LAUNCHES the app to ask it (Thunderbird, Automator, TextEdit and Script Editor popped up on the user, D-40)."""
    try:
        root = ET.fromstring(f.read_bytes())
    except Exception:
        return []
    suites = []
    for su in root.iter("suite"):
        name = _ident(su.get("name"))
        if not name or name in _SKIP_SUITES:
            continue
        cmds = [c for c in (_ident(x.get("name")) for x in su.iter("command")) if c][:8]
        classes = [c for c in (_ident(x.get("name")) for x in su.iter("class")) if c][:5]
        if cmds or classes:
            suites.append((name, cmds + ([f"(objects: {', '.join(classes)})"] if classes else [])))
    return suites[:4]


def inspect_app(app: Path) -> AppInfo | None:
    pl = _plist(app)
    name = _ident(pl.get("CFBundleDisplayName") or pl.get("CFBundleName") or app.stem) or _ident(app.stem)
    if not name:
        return None
    info = AppInfo(name=app.stem if _ident(app.stem) else name, path=app)
    info.bundle_id = _ident(pl.get("CFBundleIdentifier")) or ""
    info.version = _ident(pl.get("CFBundleShortVersionString")) or ""
    info.category = (_ident(str(pl.get("LSApplicationCategoryType", "")).split(".")[-1]) or "").replace("-", " ")
    for t in pl.get("CFBundleURLTypes") or []:
        for sch in (t or {}).get("CFBundleURLSchemes") or []:
            s = str(sch)
            if re.fullmatch(r"[a-z][a-z0-9+.-]{1,30}", s) and s not in ("http", "https", "file", "mailto"):
                info.schemes.append(s)
    info.schemes = list(dict.fromkeys(info.schemes))[:4]
    f = _sdef_file(app, pl)
    info.suites = _sdef(f) if f else []
    info.scriptable = f is not None or pl.get("NSAppleScriptEnabled") in (True, "YES", "1", 1)
    if info.name in CLI:
        rel, how = CLI[info.name]
        if not rel or (app / rel).exists():
            info.cli = f"{how}" + (f"  [binary: \"{app / rel}\"]" if rel else "")
    return info


def body(a: AppInfo) -> str:
    q = a.name.replace('"', "")
    lines = [f"# {a.name}", "",
             f"Bundle {a.bundle_id or '?'}{', version ' + a.version if a.version else ''}"
             f"{', ' + a.category if a.category else ''}. Path: {a.path}"]
    if a.name in CURATED:
        lines += ["", CURATED[a.name]]
    if a.name in SENSITIVE:
        lines += ["", f"Open: open_app name=\"{q}\". Nothing else in this app without the user doing it."]
        return "\n".join(lines) + "\n"
    lines += ["", f"Open: open_app name=\"{q}\". Quit: applescript `tell application \"{q}\" to quit` (it may ask about unsaved work)."]
    if a.suites:
        lines += ["", f"AppleScript (`tell application \"{q}\" to …`), from its dictionary:"]
        for su, cmds in a.suites:
            lines.append(f"- {su}: {', '.join(cmds)}")
        lines.append(f"Full dictionary if needed: run_shell `sdef \"{a.path}\" | head -c 6000`.")
    elif a.scriptable:
        lines += ["", "Scriptable (basic): launch, open a file, count windows, quit. It has no dictionary file."]
    else:
        lines += ["", "No AppleScript dictionary: drive it through its UI."]
    if a.schemes:
        lines += ["", "Links it opens: " + ", ".join(f"{s}://" for s in a.schemes) + " (run_shell `open \"<link>\"`)."]
    if a.cli:
        lines += ["", f"Command line: {a.cli}"]
    lines += ["", f"UI: open_app, then ui_tree app=\"{q}\" lists buttons, fields and menus with refs; ui_act presses "
                  "or sets them; menus: ui_act show_menu on the menu bar item. Shortcuts: input_key (e.g. cmd+n). "
                  "If ui_tree is nearly empty, use look on a screenshot. Anything that sends, posts, buys, deletes "
                  "or changes settings asks the user first."]
    return "\n".join(lines) + "\n"


def skill_md(a: AppInfo) -> str:
    kind = "scriptable" if a.scriptable else "UI-driven"
    words = re.sub(r"[^A-Za-z0-9 ]+", " ", a.name)
    desc = (f"Use the {a.name} app ({kind}{', ' + a.category if a.category else ''}): open it and operate it. "
            f"Keywords: {words}, {a.bundle_id}.")
    fm = {"name": slug(a.name), "description": desc, "license": "MIT",
          "metadata": {"timmy": {"listed": False, "tools": _tools_for(a)}}}
    # JSON is valid YAML, and it quotes everything safely
    head = "\n".join(f"{k}: {json.dumps(v)}" for k, v in fm.items())
    return f"---\n{head}\n---\n{body(a)}"


def _tools_for(a: AppInfo) -> list[str]:
    if a.name in SENSITIVE:
        return ["open_app"]
    return ["open_app", "applescript", "ui_tree", "ui_act", "input_key", "input_type"]


OWN_BUNDLE = "io.github.mrpythoneer.timmy"


def scan(dirs: Iterable[Path] = APP_DIRS) -> list[AppInfo]:
    seen: dict[str, AppInfo] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for app in sorted(d.glob("*.app")) + ([FINDER] if d == APP_DIRS[1] else []):
            info = inspect_app(app)
            if info and info.bundle_id.startswith(OWN_BUNDLE):       # "hey Timmy, …" is not about the Timmy app
                continue
            if info and slug(info.name) not in seen:
                seen[slug(info.name)] = info
    return list(seen.values())


SCAN_VERSION = 4       # bump when the drawers' text changes, so they are rewritten once


def fingerprint(dirs: Iterable[Path] = APP_DIRS) -> str:
    names = []
    for d in dirs:
        if d.is_dir():
            names += sorted(p.name for p in d.glob("*.app"))
    # not hash(): Python salts it per process, so every start looked stale and rescanned every app (D-40)
    return hashlib.sha256(json.dumps([SCAN_VERSION, names]).encode()).hexdigest()


def generate(out_dir: Path, dirs: Iterable[Path] = APP_DIRS) -> dict:
    """(Re)write every app drawer; drop drawers of apps that are gone. Returns a short report."""
    out_dir = Path(out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    apps = scan(dirs)
    keep = set()
    for a in apps:
        d = out_dir / slug(a.name)
        d.mkdir(exist_ok=True)
        text = skill_md(a)
        md = d / "SKILL.md"
        if not md.exists() or md.read_text() != text:
            md.write_text(text)
        keep.add(d.name)
    removed = []
    for d in out_dir.iterdir():
        if d.is_dir() and d.name.startswith("app-") and d.name not in keep:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
            removed.append(d.name)
    (out_dir / ".fingerprint").write_text(fingerprint(dirs))
    return {"apps": len(apps), "scriptable": sum(a.scriptable for a in apps), "removed": removed,
            "dir": str(out_dir)}


def refresh_if_stale(home: Path | str = "~/.timmy") -> dict | None:
    out = Path(os.path.expandvars(str(home))).expanduser() / "app-drawers"
    fp = out / ".fingerprint"
    if fp.exists() and fp.read_text() == fingerprint():
        return None
    return generate(out)
