"""App bridges: one small MCP server per app that has a real, documented way in (DECISIONS D-74).

`python -m timmy_core.bridges music` serves music.py over stdio. Timmy starts it when the drawer app-music opens
(skills/catalog.py attaches it) and stops it when the request is done.

Why code and not the model: the model only fills in the arguments. The scripts are fixed, arguments travel as
arguments (never pasted into a script), and files go through Timmy's own policy. So a page or a song title can't
turn into a command.
"""
from __future__ import annotations

import functools
import importlib
from pathlib import Path

HERE = Path(__file__).parent
# file name -> drawer name, where they differ
_SLUGS = {"vscode": "visual-studio-code", "chrome": "google-chrome", "word": "microsoft-word", "excel": "microsoft-excel",
          "powerpoint": "microsoft-powerpoint", "outlook": "microsoft-outlook", "trilium": "trilium-notes",
          "quicktime": "quicktime-player", "classcapture": "classcapture", "bambu": "bambustudio"}


def names() -> list[str]:
    return sorted(p.stem for p in HERE.glob("*.py") if not p.stem.startswith("_") and p.stem != "lib")


def drawer_of(name: str) -> str:
    return "app-" + _SLUGS.get(name, name.replace("_", "-"))


@functools.lru_cache(maxsize=None)
def load(name: str):
    """The Bridge object of one app. Bridge modules import only the standard library, lib and the small `_` helpers here, so this is cheap."""
    return importlib.import_module(f"{__name__}.{name}").bridge


@functools.lru_cache(maxsize=1)
def by_drawer() -> dict[str, str]:
    return {drawer_of(n): n for n in names()}
