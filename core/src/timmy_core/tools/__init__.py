"""Tool registry.

ALL_TOOLS keeps a fixed order (by each tool's ``priority``, then name), so the
tool list sent to the model is stable between turns and runs.
``tools_for(categories, limit)`` returns the highest-priority tools in those
categories; ``final_answer`` is always included because the loop needs it.
"""
from __future__ import annotations

from .base import Tier, Tool, ToolContext, ToolResult
from .browser import BROWSER_TOOLS
from .fs import FsCopy, FsList, FsMove, FsRead, FsSearch, FsTrash, FsWrite
from .notes import FinalAnswer, ReadNotes, WriteNote
from .osa import AppleScript, Notify, ShortcutsRun
from .shell import RunShell
from .skills import ActivateSkill, FindTools
from .system import ClipboardRead, ClipboardWrite, OpenApp, OpenUrl, SystemInfo
from .ui import (InputClick, InputKey, InputScroll, InputType, Ocr, Screenshot, UiAct, UiTree,
                 WindowManage)

_CLASSES: list[type[Tool]] = [
    FinalAnswer, RunShell, FsRead, FsList, FsWrite, UiTree, UiAct, FsSearch, OpenApp, AppleScript,
    FsTrash, FsMove, FsCopy, WindowManage, Screenshot, InputClick, InputType, InputKey, ClipboardRead,
    ClipboardWrite, OpenUrl, Notify, SystemInfo, Ocr, InputScroll, ShortcutsRun, ReadNotes, WriteNote,
    *BROWSER_TOOLS, ActivateSkill, FindTools,   # Phase 4 drawers: the loop adds these itself, see agent/loop.py
]

# look (perception) is written separately; skip it if it can't be imported yet.
try:
    from .perception import Look as _Look
except Exception:  # pragma: no cover - depends on the perception module
    _Look = None
if _Look is not None:
    _CLASSES.append(_Look)

ALL_TOOLS: dict[str, Tool] = {
    t.name: t for t in sorted((c() for c in _CLASSES), key=lambda t: (t.priority, t.name))
}


def get_tool(name: str) -> Tool | None:
    return ALL_TOOLS.get(name)


def tools_for(categories: set[str] | list[str] | tuple[str, ...], limit: int = 10) -> list[Tool]:
    cats = set(categories)
    picked = [t for t in ALL_TOOLS.values() if t.category in cats or t.name == "final_answer"]
    return picked[: max(1, limit)]


__all__ = ["ALL_TOOLS", "get_tool", "tools_for", "Tool", "ToolContext", "ToolResult", "Tier"]
