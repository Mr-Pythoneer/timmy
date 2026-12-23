"""Visual Studio Code, through its `code` command and its own list of recent folders."""
import json
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, limit, run

bridge = Bridge("Visual Studio Code", "com.microsoft.VSCode", keep_open=True, about="""
Shows files and folders to the user in the editor. open_path opens a file or a folder, open_at_line jumps to a line,
compare_files shows two files side by side. To read or change a file yourself use the fs_ tools, not this app.""")

_STATE = Path("~/Library/Application Support/Code/User/globalStorage/storage.json")


def _code(*args) -> str:
    return run([bridge.path / "Contents/Resources/app/bin/code", *args], timeout=40)


def _any(path: str) -> Path:
    try:
        return in_path(path)
    except BridgeError as e:
        if "There is no" not in str(e):
            raise
    try:
        return in_path(path, folder=True)
    except BridgeError:
        raise BridgeError(f"There is no file or folder {path}.") from None


@bridge.tool(1)
def open_path(path: str, new_window: bool = False) -> str:
    """Open a file or a folder in VS Code."""
    p = _any(path)
    _code(*(["--new-window"] if new_window else []), p)
    return f"Opened {p} in VS Code."


@bridge.tool(1)
def open_at_line(path: str, line: int) -> str:
    """Open a file in VS Code with the cursor on a line (1 is the first)."""
    p, n = in_path(path), max(1, int(line))
    _code("--goto", f"{p}:{n}")
    return f"Opened {p} at line {n}."


@bridge.tool(1)
def compare_files(first: str, second: str) -> str:
    """Show the differences between two files side by side in VS Code."""
    a, b = in_path(first), in_path(second)
    _code("--diff", a, b)
    return f"VS Code shows {a.name} against {b.name}."


@bridge.tool(0)
def extensions() -> str:
    """The installed extensions with their versions."""
    return _code("--list-extensions", "--show-versions").strip() or "No extensions are installed."


@bridge.tool(0)
def recent_folders(count: int = 10) -> str:
    """Folders and files opened lately in VS Code, newest first."""
    f = _STATE.expanduser()
    try:
        menus = json.loads(f.read_text())["lastKnownMenubarData"]
    except (OSError, ValueError, KeyError):
        raise BridgeError("VS Code hasn't kept a list of recent folders yet.") from None
    found: dict[str, list[str]] = {"openRecentFolder": [], "openRecentFile": []}

    def walk(x) -> None:
        if isinstance(x, dict):
            uri = x.get("uri")
            if x.get("id") in found and isinstance(uri, dict) and uri.get("scheme") == "file":
                found[x["id"]].append(str(uri.get("path")))
        for v in x.values() if isinstance(x, dict) else x if isinstance(x, list) else ():
            walk(v)
    walk(menus)
    n = limit(count)
    parts = [f"{title}:\n" + "\n".join(found[k][:n]) for k, title in (("openRecentFolder", "Folders"), ("openRecentFile", "Files")) if found[k]]
    return "\n".join(parts) or "Nothing was opened lately."


def setup(ws: Path) -> None:
    (ws / "a.txt").write_text("one\ntwo\n")
    (ws / "b.txt").write_text("one\nthree\n")


SAMPLES = {"open_path": {"path": "a.txt", "new_window": True}, "open_at_line": {"path": "a.txt", "line": 2},
           "compare_files": {"first": "a.txt", "second": "b.txt"}, "extensions": {}, "recent_folders": {"count": 5}}
