"""Unity Hub, from its own files. Hub 4 no longer answers `-- --headless` (its own text says so), and nothing here
needs the Hub to be open. A project opens with the editor's documented -projectPath."""
import json
from pathlib import Path

from .lib import Bridge, BridgeError, plist, run, sqlite_rows

bridge = Bridge("Unity Hub", "com.unity3d.unityhub", keep_open=True, about="""
projects lists the Unity projects with their editor version and folder, editors lists the installed Unity versions,
open_project opens a listed project in the right editor. Projects can be on an external drive that isn't plugged in.""")

_HUB = Path("~/Library/Application Support/UnityHub")


def _read(name: str):
    try:
        return json.loads((_HUB.expanduser() / name).read_text())
    except (OSError, ValueError):
        return None


def _projects() -> list[dict]:
    try:
        rows = [json.loads(d) for (d,) in sqlite_rows(_HUB.expanduser() / "hub.db", "select data from projects")]
    except (BridgeError, ValueError):
        rows = list(((_read("projects-v1.json") or {}).get("data") or {}).values())      # before Hub 4
    return sorted((r for r in rows if isinstance(r, dict) and r.get("path")), key=lambda r: str(r.get("title")).casefold())


def _missing(p: Path) -> str:
    drive = Path(*p.parts[:3])
    return f"the drive {p.parts[2]} isn't plugged in" if p.parts[1:2] == ("Volumes",) and not drive.exists() else "it isn't there any more"


def _editors() -> tuple[dict[str, Path], list[str]]:
    """version -> Unity.app, and what couldn't be looked at."""
    own = _read("secondaryInstallPath.json")
    found, notes = {}, []
    for d in [Path("/Applications/Unity/Hub/Editor"), *([Path(own)] if isinstance(own, str) and own else [])]:
        if not d.is_dir():
            if str(d) == own:
                notes.append(f"Unity's install folder {d}: {_missing(d)}.")
            continue
        for app in sorted(d.glob("*/Unity.app")):
            try:
                v = str(plist(app / "Contents/Info.plist").get("CFBundleVersion") or app.parent.name)
            except (OSError, ValueError):
                v = app.parent.name
            found.setdefault(v, app)
            found.setdefault(app.parent.name, app)
    return found, notes


@bridge.tool(0)
def editors() -> str:
    """The Unity versions installed on this Mac and where they are."""
    found, notes = _editors()
    return "\n".join([*(f"{v}  {app}" for v, app in found.items()), *notes]) or "No Unity editor is installed."


@bridge.tool(0)
def projects() -> str:
    """The projects in Unity Hub: name, Unity version, folder."""
    out = []
    for r in _projects():
        p = Path(r["path"])
        out.append(f"{r.get('title') or p.name}  Unity {r.get('version') or '?'}  {p}{'' if p.is_dir() else f'  ({_missing(p)})'}")
    return "\n".join(out) or "Unity Hub has no projects."


@bridge.tool(2)
def open_project(name: str) -> str:
    """Open a project from Unity Hub's list in its Unity version. Its editor scripts run."""
    want = name.strip().casefold()
    rows = _projects()
    hits = [r for r in rows if want in (str(r.get("title")).casefold(), str(r["path"]).casefold())] or \
           [r for r in rows if want and want in str(r.get("title")).casefold()]
    if len(hits) != 1:
        names = ", ".join(str(r.get("title")) for r in (hits or rows)) or "none"
        raise BridgeError(f"{'More than one project fits' if hits else 'No project is called'} {name!r}. Projects: {names}.")
    p, version = Path(hits[0]["path"]), str(hits[0].get("version"))
    if not p.is_dir():
        raise BridgeError(f"Can't open {p}: {_missing(p)}.")
    found, notes = _editors()
    if version not in found:
        raise BridgeError(f"Unity {version}, which this project needs, isn't installed here. {' '.join(notes)}".strip())
    run(["/usr/bin/open", "-n", "-a", found[version], "--args", "-projectPath", p], timeout=30)
    return f"Unity {version} is opening {p}. That can take a few minutes."


SAMPLES = {"editors": {}, "projects": {}, "open_project": {"name": "My Game"}}
