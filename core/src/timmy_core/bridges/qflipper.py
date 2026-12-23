"""qFlipper, through its command-line twin. Only `backup` is ever called: it reads the Flipper's internal memory.
Without a command qFlipper-cli updates the firmware, so the word "backup" is fixed below and never optional."""
import time
from pathlib import Path

from .lib import Bridge, BridgeError, made, out_path, run

bridge = Bridge("qFlipper", "com.yourcompany.qFlipper", keep_open=True, about="""
Flipper Zero on a USB cable. device says whether one is connected, backup saves its settings to a file in the
workspace (not the SD card). Firmware, restore and erase are only for the user, in qFlipper itself.""")


def _ports() -> list[Path]:
    return sorted(Path("/dev").glob("cu.usbmodemflip_*"))


@bridge.tool(0)
def device() -> str:
    """Whether a Flipper Zero is connected by USB, and its name."""
    found = [p.name.removeprefix("cu.usbmodemflip_").removesuffix("1") for p in _ports()]
    return f"Connected: {', '.join(found)}." if found else "No Flipper is connected. It has to be on, unlocked and on a USB data cable."


@bridge.tool(1)
def backup(name: str = "") -> str:
    """Save the connected Flipper's internal memory (settings, pairings) to a .tgz file in the workspace."""
    if len(_ports()) != 1:
        raise BridgeError("Connect one Flipper by USB first." if not _ports() else "More than one Flipper is connected. Leave only one.")
    if bridge.running():
        raise BridgeError("qFlipper is open and holds the Flipper. The user has to quit it first.")
    out = out_path(name.strip() or time.strftime("flipper-backup-%Y-%m-%d-%H%M%S"), ".tgz")
    run([bridge.path / "Contents/MacOS/qFlipper-cli", "backup", out], timeout=55)
    return made(out)


SAMPLES = {"device": {}, "backup": {"name": "flipper-test"}}
