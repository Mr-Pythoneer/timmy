"""kitty: a new window in a folder, and a look at what is open. No text ever goes into a terminal from here."""
import json
import os
import re
import tempfile
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, run

bridge = Bridge("kitty", "net.kovidgoyal.kitty", keep_open=True, about="""
The user's terminal. open_folder opens a new kitty window in a folder for the user. windows lists what is open, if the
user has switched on remote control. To run a command yourself use run_shell; nothing can be typed into kitty.""")

_HOW = ("kitty's remote control is off. The user can switch it on with two lines in ~/.config/kitty/kitty.conf, then restart kitty: "
        "allow_remote_control socket-only   and   listen_on unix:/tmp/kitty")


def _socket() -> str:
    """The newest socket named by listen_on. kitty adds -<its process number> to the name."""
    try:
        conf = Path("~/.config/kitty/kitty.conf").expanduser().read_text()
    except OSError:
        raise BridgeError(_HOW) from None
    have = dict(re.findall(r"^\s*(allow_remote_control|listen_on)\s+(\S+)", conf, re.M))
    if have.get("allow_remote_control", "no") in ("no", "n", "false") or not have.get("listen_on", "").startswith("unix:"):
        raise BridgeError(_HOW)
    name = Path(tempfile.gettempdir()) / os.path.expandvars(have["listen_on"][5:])
    pattern = name.name.replace("{kitty_pid}", "*") if "{kitty_pid}" in name.name else name.name + "-*"
    found = sorted((p for p in name.parent.glob(pattern) if p.is_socket()), key=lambda p: p.stat().st_mtime)
    if not found:
        raise BridgeError("kitty isn't open, or was started before remote control was switched on.")
    return f"unix:{found[-1]}"


@bridge.tool(0)
def windows() -> str:
    """The open kitty tabs and windows: title, folder, and the program in front."""
    raw = run([bridge.path / "Contents/MacOS/kitten", "@", "--to", _socket(), "ls"], timeout=15)
    try:
        tree = json.loads(raw)
    except ValueError:
        raise BridgeError("kitty gave no list of windows.") from None
    out = []
    for o in tree:
        for t in o.get("tabs") or []:
            out.append(f"Tab {t.get('title')!r}")
            for w in t.get("windows") or []:         # only names: command lines and environments can hold secrets
                front = [os.path.basename(str((p.get("cmdline") or ["?"])[0])) for p in w.get("foreground_processes") or []]
                out.append(f"  {w.get('title')!r} in {w.get('cwd')}, running {', '.join(front) or 'nothing'}")
    return "\n".join(out) or "No windows are open."


@bridge.tool(1)
def open_folder(folder: str) -> str:
    """Open a new kitty window in a folder, for the user to type in."""
    p = in_path(folder, folder=True)
    run(["/usr/bin/open", "-n", "-a", bridge.path, "--args", f"--directory={p}"], timeout=30)
    return f"Opened a kitty window in {p}."


def setup(ws: Path) -> None:
    (ws / "proj").mkdir(exist_ok=True)


SAMPLES = {"windows": {}, "open_folder": {"folder": "proj"}}
