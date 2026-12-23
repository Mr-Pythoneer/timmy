"""PyCharm, the way JetBrains documents it for the Mac: `open -na PyCharm.app --args …`. (The program inside the app
would keep running for as long as PyCharm is open, so it isn't called directly.)"""
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, limit, run

bridge = Bridge("PyCharm", "com.jetbrains.pycharm", keep_open=True, about="""
Shows projects and files to the user in PyCharm. recent_projects gives the folders, open_project opens one,
open_at_line opens a file at a line. To read or change a file yourself use the fs_ tools, not this app.""")

_CONFIG = Path("~/Library/Application Support/JetBrains")


def _pycharm(*args) -> None:
    run(["/usr/bin/open", "-n", "-a", bridge.path, "--args", *args], timeout=30)


@bridge.tool(1)
def open_project(folder: str) -> str:
    """Open a project folder in PyCharm."""
    p = in_path(folder, folder=True)
    _pycharm(p)
    return f"PyCharm is opening {p}. It may ask the user whether to trust the project, or which window to use."


@bridge.tool(1)
def open_at_line(path: str, line: int = 1) -> str:
    """Open a file in PyCharm with the cursor on a line (1 is the first)."""
    p, n = in_path(path), max(1, int(line))
    _pycharm("--line", n, p)
    return f"PyCharm is opening {p} at line {n}."


@bridge.tool(1)
def compare_files(first: str, second: str) -> str:
    """Show the differences between two files in PyCharm."""
    a, b = in_path(first), in_path(second)
    _pycharm("diff", a, b)
    return f"PyCharm shows {a.name} against {b.name}."


def _version(f: Path) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", f.parent.parent.name)]


@bridge.tool(0)
def recent_projects(count: int = 15) -> str:
    """Projects opened lately in PyCharm, newest first, with their folders."""
    files = sorted(_CONFIG.expanduser().glob("PyCharm*/options/recentProjects.xml"), key=_version)
    if not files:
        raise BridgeError("PyCharm has no recent projects yet.")
    try:
        root = ET.parse(files[-1]).getroot()
    except (ET.ParseError, OSError):
        raise BridgeError("PyCharm's list of recent projects can't be read right now.") from None
    seen = []
    for e in root.iter("entry"):
        meta = e.find("./value/RecentProjectMetaInfo")
        if meta is None or str(e.get("key")).startswith("$APPLICATION"):      # PyCharm's own places
            continue
        when = {o.get("name"): o.get("value") for o in meta.findall("option")}.get("activationTimestamp") or "0"
        p = Path(str(e.get("key")).replace("$USER_HOME$", str(Path.home())))
        seen.append((int(when) if when.isdigit() else 0, p))
    seen.sort(reverse=True)
    return "\n".join(f"{p}{'' if p.is_dir() else '  (not there any more)'}" for _, p in seen[:limit(count)]) or "No recent projects."


def setup(ws: Path) -> None:
    (ws / "proj").mkdir(exist_ok=True)
    (ws / "proj/main.py").write_text("print(1)\nprint(2)\n")
    (ws / "proj/other.py").write_text("print(1)\n")


SAMPLES = {"open_project": {"folder": "proj"}, "open_at_line": {"path": "proj/main.py", "line": 2},
           "compare_files": {"first": "proj/main.py", "second": "proj/other.py"}, "recent_projects": {"count": 5}}
