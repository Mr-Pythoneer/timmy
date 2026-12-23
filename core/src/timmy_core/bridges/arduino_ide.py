"""Arduino IDE, through the arduino-cli it brings along, with the user's own boards and libraries. Installs nothing."""
import hashlib
import json
import re
import tempfile
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, limit, run

bridge = Bridge("Arduino IDE", "cc.arduino.IDE2", """
connected_boards shows what is plugged in and its port. find_board gives the board code (like arduino:avr:uno) that
compile_sketch needs. Compile first; upload_sketch then puts that build on the board and always asks the user.""")


def _cli(*args: object, timeout: float = 30, ok: tuple = (0,)) -> str:
    return run([bridge.path / "Contents/Resources/app/lib/backend/resources/arduino-cli", "--no-color", *args], timeout=timeout, ok=ok)


def _json(*args: object, **how: object) -> dict:
    try:
        d = json.loads(_cli("--json", *args, **how) or "{}")
    except ValueError:
        raise BridgeError("arduino-cli gave no readable answer.") from None
    return d if isinstance(d, dict) else {}


def _sketch(file: str, board: str) -> tuple[Path, Path]:
    """The sketch folder and where its build goes: always the same place, so a stopped build carries on."""
    ino = in_path(file, ".ino")
    if ino.stem != ino.parent.name:
        raise BridgeError(f"Arduino wants {ino.name} in a folder called {ino.stem}.")
    if not re.fullmatch(r"[\w.-]+:[\w.-]+:[\w.-]+(:[\w.-]+=[\w.-]+(,[\w.-]+=[\w.-]+)*)?", board) or board.startswith("-"):
        raise BridgeError("board is a code like arduino:avr:uno. find_board gives it.")
    inside = {p.name.lower(): p for p in ino.parent.iterdir()}
    for y in ("sketch.yaml", "sketch.yml"):
        # a build profile in there makes arduino-cli download and install whole board families, also with -b given
        if y in inside and not all(re.fullmatch(r"\s*(#.*)?|default_(fqbn|port|protocol|programmer): *[\w.:/=,-]*\s*", x)
                                   for x in inside[y].read_text("utf-8", errors="replace").splitlines()):
            raise BridgeError(f"This sketch's {y} can make Arduino download and install things. The user has to compile it in Arduino IDE.")
    if "build_opt.h" in inside:
        raise BridgeError("This sketch has a build_opt.h, which can make the compiler start other programs. "
                          "The user has to compile it in Arduino IDE.")
    key = hashlib.sha256(f"{ino.parent}|{board}".encode()).hexdigest()[:16]
    return ino.parent, Path(tempfile.gettempdir()) / "timmy-arduino" / key


@bridge.tool(0)
def connected_boards() -> str:
    """The ports with something plugged in, and which board it is if known."""
    out = []
    for p in _json("board", "list").get("detected_ports") or []:
        port = p.get("port") or {}
        known = ", ".join(f"{b.get('name')} ({b.get('fqbn')})" for b in p.get("matching_boards") or [])
        if known or (port.get("properties") or {}).get("vid"):         # leaves out Bluetooth and the Mac's own ports
            out.append(f"{port.get('address')}: {known or 'a USB device, board type unknown'}")
    return "\n".join(out) or "No board is connected."


@bridge.tool(0)
def installed(what: str = "cores") -> str:
    """What is installed. what is cores (board families) or libraries."""
    if what == "cores":
        rows = [f"{p.get('id')} {p.get('installed_version')}" for p in _json("core", "list").get("platforms") or []]
    elif what == "libraries":
        rows = [f"{x['library'].get('name')} {x['library'].get('version')}" for x in _json("lib", "list").get("installed_libraries") or []
                if x.get("library")]
    else:
        return "what is cores or libraries."
    return "\n".join(rows) or f"No {what} are installed."


@bridge.tool(0)
def find_board(text: str, count: int = 15) -> str:
    """Find a board's code by its name, among the installed board families."""
    words = re.findall(r"\w+", text)
    if not words:
        return "Give a part of the board's name, like uno or esp32 dev."
    rows = [f"{b.get('name')}: {b.get('fqbn')}" for b in _json("board", "listall", *words).get("boards") or []]
    n = limit(count)
    return "\n".join(rows[:n]) + (f"\n… and {len(rows) - n} more" if len(rows) > n else "") or "No installed board is called that."


@bridge.tool(1)
def compile_sketch(file: str, board: str) -> str:
    """Compile a sketch and show errors or its size. file is the .ino file, board a code like arduino:avr:uno. Doesn't touch the board."""
    folder, build = _sketch(file, board)
    build.mkdir(parents=True, exist_ok=True)
    try:
        d = _json("compile", "-b", board, "--build-path", build, "--warnings", "default", folder, timeout=55, ok=(0, 1))
    except BridgeError as e:
        if "didn't finish" in str(e):
            raise BridgeError("Not finished in 55 s; big board families are slow the first time. Call compile_sketch again: it carries on.") from None
        raise
    errors = str(d.get("compiler_err") or "").strip()
    if not d.get("success"):
        return f"It doesn't compile.\n{errors[:4000] or d.get('error') or 'No reason given.'}"
    return "\n".join(["It compiles.", str(d.get("compiler_out") or "").strip()[-600:], *([f"Warnings:\n{errors[:3000]}"] if errors else [])])


@bridge.tool(3)
def upload_sketch(file: str, board: str, port: str) -> str:
    """Put a compiled sketch on a connected board, replacing what is on it. port is like /dev/cu.usbmodem101. Compile it first."""
    folder, build = _sketch(file, board)
    if not re.fullmatch(r"/dev/cu\.[\w.-]+", port) or not Path(port).exists():
        raise BridgeError(f"Nothing is connected at {port}. connected_boards shows the ports.")
    ino = folder / f"{folder.name}.ino"
    built = [p for p in build.glob(f"{ino.name}.*") if p.suffix in (".hex", ".bin", ".elf", ".uf2")]
    if not built:
        raise BridgeError("Compile it first, with the same board.")
    newest = max(p.stat().st_mtime for p in folder.rglob("*") if p.is_file())
    if newest > max(p.stat().st_mtime for p in built):
        raise BridgeError("The sketch changed after it was compiled. Compile it again first.")
    return "Uploaded.\n" + _cli("upload", "-b", board, "-p", port, "--input-dir", build, folder, timeout=55)[-1500:]


def setup(ws: Path) -> None:
    (ws / "blink").mkdir(exist_ok=True)
    (ws / "blink" / "blink.ino").write_text("void setup() {}\nvoid loop() {}\n")


SAMPLES = {"connected_boards": {}, "installed": {"what": "libraries"}, "find_board": {"text": "uno"},
           "compile_sketch": {"file": "blink/blink.ino", "board": "arduino:avr:uno"},
           "upload_sketch": {"file": "blink/blink.ino", "board": "arduino:avr:uno", "port": "/dev/cu.none"}}
