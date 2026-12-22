"""Clearing screenshots: they are kept only for the current session (SECURITY.md), unless debug is on."""
from __future__ import annotations

import os
import stat
from pathlib import Path

_IMAGES = (".png", ".jpg")


def clear_shots(folder: Path | str) -> int:
    """Delete the ``*.png``/``*.jpg`` files directly in ``folder`` and directly in its (per-session)
    subfolders. Returns how many were deleted.

    Nothing else goes: not other files, not deeper folders, not the folders themselves. Symlinks are
    never followed or deleted, and a ``folder`` that is itself a symlink is left alone. The caller
    decides whether debug mode says to keep them."""
    return _clear(Path(folder), None, subfolders=True)


def _clear(path: Path | str, parent_fd: int | None, *, subfolders: bool) -> int:
    # Work through folder handles opened with O_NOFOLLOW, so a folder swapped for a symlink halfway
    # through can't redirect a delete.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:                                     # missing, a symlink, or not a folder
        return 0
    n = 0
    try:
        for name in os.listdir(fd):
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode) and subfolders:
                    n += _clear(name, fd, subfolders=False)
                elif stat.S_ISREG(mode) and name.lower().endswith(_IMAGES):
                    os.unlink(name, dir_fd=fd)
                    n += 1
            except OSError:                             # gone already, or not ours: skip it
                continue
    finally:
        os.close(fd)
    return n


__all__ = ["clear_shots"]
