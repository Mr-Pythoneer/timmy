"""Not an app: how the Apple app bridges get lists out of AppleScript. Fields and records are joined with two control
characters that never occur in a name or a text. They travel as the last two arguments, because `character id 31` means
something else inside apps that have their own `character` class (Mail, TextEdit)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .lib import Bridge

FS, RS = "\x1f", "\x1e"


def rows(bridge: Bridge, body: str, *args: Any, **kw: Any) -> list[list[str]]:
    """`body` adds to `out`: fields with `& fs &`, and `& rs` after each record. Empty values come back as ""."""
    raw = bridge.osa('set {fs, rs, out} to {item -2 of argv, item -1 of argv, ""}\n' + body + "\nreturn out", *args, FS, RS, **kw)
    return [["" if f == "missing value" else f.strip() for f in r.split(FS)] for r in raw.split(RS) if r.strip()]


def when(iso: str) -> str:
    """2026-12-24T17:00:00 (from `(d as «class isot») as string`) in a form that's easy to read out."""
    try:
        return datetime.fromisoformat(iso).strftime("%a %d %b %Y %H:%M")
    except ValueError:
        return ""


def num(s: str) -> float:
    try:
        return float(s.replace(",", "."))       # AppleScript writes numbers the way the Mac's language does
    except ValueError:
        return 0.0


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"
