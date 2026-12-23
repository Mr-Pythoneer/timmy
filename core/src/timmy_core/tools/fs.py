"""File tools: fs_list, fs_read, fs_write, fs_move, fs_copy, fs_trash, fs_search.

Paths: ``~`` is expanded and relative paths are taken from the workspace.
Tiers come from ``ctx.policy.path_tier`` (the policy may raise them further).
As defence in depth these tools also refuse blocklisted paths themselves, using
``policy.is_blocked_read`` plus their own built-in list, so a policy bug cannot
leak ``~/.ssh`` or rewrite the audit log.

Every overwrite first copies the old file to
``<quarantine>/<timestamp>/<absolute path>`` and records undo information.
"""
from __future__ import annotations

import asyncio
import difflib
import filecmp
import fnmatch
import os
import re
import shutil
import stat
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

from .base import Tier, Tool, ToolContext, ToolResult, cfg_data, cfg_home, params, short, tool_cfg
from .osa import as_str, run_osascript

TEXT_SNIFF = 8192
MAX_DIFF_CHARS = 200_000
SEARCH_FILE_CAP = 2_000_000          # content search skips files bigger than this
SEARCH_TOTAL_CAP = 200_000_000       # and stops after reading this many bytes
SEARCH_TIME_CAP = 15.0
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".Trash", ".cache"}


# ---------------------------------------------------------------- paths

def workspace_of(ctx: ToolContext) -> Path:
    return Path(os.path.expandvars(str(ctx.workspace))).expanduser().resolve()


def resolve_path(path: str | os.PathLike, ctx: ToolContext, *, follow: bool = True) -> Path:
    """Expand ~ and $VARS, anchor relative paths at the workspace, normalise.

    follow=False keeps a final symlink itself (for move/trash of the link).
    """
    p = Path(os.path.expandvars(str(path))).expanduser()
    if not p.is_absolute():
        p = workspace_of(ctx) / p
    if follow:
        return p.resolve()
    p = Path(os.path.normpath(p))
    if p.name in ("", ".", ".."):
        return p.resolve()
    return p.parent.resolve() / p.name


def is_under(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def in_workspace(p: Path, ctx: ToolContext) -> bool:
    return is_under(p, workspace_of(ctx))


def _builtin_blocklist(ctx: ToolContext) -> list[Path]:
    from timmy_core.config import REPO_ROOT
    home = Path.home()
    lib = home / "Library"
    sup = lib / "Application Support"
    out = [home / ".ssh", home / ".gnupg", lib / "Keychains", Path("/Library/Keychains"),
           Path("/private/var/db"), lib / "Cookies", lib / "Safari", lib / "Mail", lib / "Messages",
           lib / "Containers/com.apple.Safari", sup / "Google/Chrome", sup / "Firefox",
           sup / "BraveSoftware", sup / "Microsoft Edge", sup / "Arc", sup / "zen",
           home / ".timmy/audit", home / ".timmy/config.yaml", home / ".timmy/defaults.json", cfg_home(ctx.cfg) / "defaults.json",
           cfg_home(ctx.cfg) / "audit", cfg_home(ctx.cfg) / "config.yaml",
           REPO_ROOT / "config", REPO_ROOT / "core/src/timmy_core/safety"]
    for item in (cfg_data(ctx.cfg).get("safety") or {}).get("read_blocklist") or []:
        out.append(Path(os.path.expandvars(str(item))).expanduser())
    resolved = []
    for b in out:
        try:
            resolved.append(b.resolve())
        except OSError:
            resolved.append(b)
    return resolved


def locally_blocked(p: Path, ctx: ToolContext) -> bool:
    cache = getattr(ctx, "_timmy_blocklist", None)
    if cache is None:
        cache = _builtin_blocklist(ctx)
        try:
            setattr(ctx, "_timmy_blocklist", cache)
        except AttributeError:
            pass
    return any(is_under(p, b) for b in cache)


def is_blocked(p: Path, ctx: ToolContext) -> bool:
    """True if the policy or the built-in list forbids touching this path."""
    pol = ctx.policy
    if pol is not None and hasattr(pol, "is_blocked_read"):
        try:
            if pol.is_blocked_read(p):
                return True
        except Exception:
            pass
    return locally_blocked(p, ctx)


def path_tier(p: Path, ctx: ToolContext, *, write: bool) -> Tier:
    if is_blocked(p, ctx):
        return Tier.DANGEROUS          # the policy turns this into BLOCK
    pol = ctx.policy
    if pol is not None and hasattr(pol, "path_tier"):
        try:
            tier, _reason = pol.path_tier(p, write=write)
            return Tier(int(tier))
        except Exception:
            return Tier.WIDE
    if not write:
        return Tier.READ
    return Tier.CONTAINED if in_workspace(p, ctx) else Tier.WIDE


def _safe_tier(fn) -> Tier:
    try:
        return fn()
    except Exception:
        return Tier.WIDE


def blocked_result(p: Path) -> ToolResult:
    return ToolResult(ok=False, output=f"Refused: {p} is on the protected list (secrets, browser data, "
                                       f"Timmy's own config or audit log). Timmy never touches it.",
                      data={"error": "blocked", "path": str(p)})


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit} ({n:,} B)"  # exact bytes too
        size /= 1024
    return f"{n} B"


def is_binary(head: bytes) -> bool:
    if b"\0" in head:
        return True
    try:
        head.decode("utf-8")
        return False
    except UnicodeDecodeError as e:
        # a multibyte char cut at the sniff boundary is fine
        return e.start < len(head) - 4


def stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def quarantine(p: Path, ctx: ToolContext, *, move: bool = False) -> Path:
    """Copy (or move) p to <quarantine>/<ts>/<absolute path>; return the new location."""
    root = ctx.quarantine_dir()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    dest = root / stamp() / str(p).lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if move:
        shutil.move(str(p), str(dest))
    elif p.is_dir() and not p.is_symlink():
        shutil.copytree(p, dest, symlinks=True)
    else:
        shutil.copy2(p, dest, follow_symlinks=False)
    return dest


def protected_root(p: Path, ctx: ToolContext) -> bool:
    """Never move/trash /, home, the workspace root, or anything containing them."""
    home = Path.home().resolve()
    for keep in (Path("/"), home, workspace_of(ctx), cfg_home(ctx.cfg).resolve()):
        if is_under(keep, p):
            return True
    return False


# ---------------------------------------------------------------- fs_list

class FsList(Tool):
    name = "fs_list"
    description = "List a folder (default: the workspace). depth>1 also lists subfolders; pattern filters names (glob)."
    parameters = params({
        "path": {"type": "string", "description": "folder; ~ and paths relative to the workspace work",
                 "default": "."},
        "depth": {"type": "integer", "default": 1, "description": "1-5"},
        "pattern": {"type": "string", "description": "glob like *.pdf"},
    }, [])
    category = "files"
    timeout_s = 20
    priority = 3
    MAX_ENTRIES = 400

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return _safe_tier(lambda: path_tier(resolve_path(args.get("path") or ".", ctx), ctx, write=False))

    def plain(self, args: dict) -> str:
        s = f"List the files in {args.get('path') or 'the workspace'}"
        if args.get("pattern"):
            s += f" matching {args['pattern']}"
        return s + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return await asyncio.to_thread(self._list, args, ctx)

    def _list(self, args: dict, ctx: ToolContext) -> ToolResult:
        root = resolve_path(args.get("path") or ".", ctx)
        if is_blocked(root, ctx):
            return blocked_result(root)
        if not root.exists():
            return ToolResult(ok=False, output=f"{root} does not exist", data={"error": "not_found"})
        if not root.is_dir():
            st = root.stat()
            return ToolResult(ok=True, output=f"f  {root}  {human_size(st.st_size)} (a file, not a folder)",
                              data={"count": 1})
        depth = max(1, min(int(args.get("depth") or 1), 5))
        pattern = args.get("pattern")
        lines: list[str] = []
        names: list[str] = []
        total = 0
        skipped = 0

        def walk(d: Path, level: int) -> None:
            nonlocal total, skipped
            try:
                items = sorted(os.scandir(d), key=lambda e: e.name.lower())
            except (PermissionError, OSError) as e:
                lines.append(f"!  {d.relative_to(root) if d != root else '.'}/  (can't open: {e.strerror})")
                return
            for e in items:
                full = Path(e.path)
                if is_blocked(full, ctx):
                    skipped += 1
                    continue
                rel = full.relative_to(root).as_posix()
                try:
                    if e.is_symlink():
                        kind, extra = "l", f"-> {os.readlink(e.path)}"
                    elif e.is_dir():
                        kind, extra = "d", ""
                    else:
                        kind, extra = "f", human_size(e.stat().st_size)
                except OSError:
                    kind, extra = "?", ""
                if not pattern or fnmatch.fnmatch(e.name.lower(), pattern.lower()):
                    total += 1
                    if len(lines) < self.MAX_ENTRIES:
                        name = rel + ("/" if kind == "d" else "")
                        lines.append(f"{kind}  {name}" + (f"  {extra}" if extra else ""))
                        names.append(name)
                if kind == "d" and level < depth:
                    walk(full, level + 1)

        walk(root, 1)
        head = f"{root}  ({total} entr{'y' if total == 1 else 'ies'}{', depth ' + str(depth) if depth > 1 else ''})"
        if total > len(lines):
            lines.append(f"[… {total - len(lines)} more not shown; narrow with pattern or depth]")
        if skipped:
            lines.append(f"[{skipped} protected item(s) hidden]")
        if not total:
            lines.append("(empty)" if not pattern else f"(nothing matches {pattern})")
        return ToolResult(ok=True, output="\n".join([head, *lines]),
                          data={"count": total, "path": str(root), "names": names})


# ---------------------------------------------------------------- fs_read

class FsRead(Tool):
    name = "fs_read"
    description = "Read a text file (optionally a range of lines). Binary files return their metadata."
    parameters = params({
        "path": {"type": "string"},
        "start_line": {"type": "integer", "default": 1},
        "max_lines": {"type": "integer", "default": 400},
    }, ["path"])
    category = "files"
    timeout_s = 20
    output_cap = 8000
    priority = 2

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return _safe_tier(lambda: path_tier(resolve_path(args.get("path", ""), ctx), ctx, write=False))

    def plain(self, args: dict) -> str:
        return f"Read the file {args.get('path', '')}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return await asyncio.to_thread(self._read, args, ctx)

    def _read(self, args: dict, ctx: ToolContext) -> ToolResult:
        p = resolve_path(args["path"], ctx)
        if is_blocked(p, ctx):
            return blocked_result(p)
        if not p.exists():
            return ToolResult(ok=False, output=f"{p} does not exist", data={"error": "not_found"})
        if p.is_dir():
            return ToolResult(ok=False, output=f"{p} is a folder; use fs_list", data={"error": "is_dir"})
        untrusted = not in_workspace(p, ctx)
        st = p.stat()
        with open(p, "rb") as f:
            head = f.read(TEXT_SNIFF)
        if is_binary(head):
            import mimetypes
            kind = mimetypes.guess_type(p.name)[0] or "unknown type"
            out = (f"{p} is a binary file ({kind}), {human_size(st.st_size)}, modified "
                   f"{datetime.fromtimestamp(st.st_mtime):%Y-%m-%d %H:%M}. Not shown as text.")
            return ToolResult(ok=True, output=out, untrusted=untrusted, source=str(p),
                              data={"binary": True, "size": st.st_size, "mime": kind, "path": str(p)})
        start = max(1, int(args.get("start_line") or 1))
        max_lines = max(1, min(int(args.get("max_lines") or 400), 5000))
        picked: list[str] = []
        total = 0
        counting = st.st_size <= 50_000_000
        with open(p, "r", encoding="utf-8", errors="replace", newline="") as f:
            for i, line in enumerate(f, 1):
                total = i
                if start <= i < start + max_lines:
                    picked.append(line)
                elif i >= start + max_lines and not counting:
                    break
        end = start + len(picked) - 1
        total_s = str(total) if counting else f"{total}+"
        if not picked:
            header = f"{p} has {total_s} lines; nothing at line {start}."
        else:
            header = f"{p}  (lines {start}-{end} of {total_s})"
        body = "".join(picked)
        return ToolResult(ok=True, output=header + "\n" + body, untrusted=untrusted, source=str(p),
                          data={"path": str(p), "start_line": start, "end_line": end, "total_lines": total,
                                "size": st.st_size})


# ---------------------------------------------------------------- fs_write

def unified_diff(old: str, new: str, p: Path) -> str:
    d = "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                     fromfile=f"a{p}", tofile=f"b{p}"))
    return d if len(d) <= MAX_DIFF_CHARS else d[:MAX_DIFF_CHARS] + "\n[… diff cut …]\n"


def _atomic_write(p: Path, data: bytes, mode_from: Path | None) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".timmy-tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode_from is not None and mode_from.exists():
            shutil.copymode(mode_from, tmp)
        else:  # mkstemp makes 0600; a new user file should get the normal umask mode (usually 0644)
            um = os.umask(0); os.umask(um)
            os.chmod(tmp, 0o666 & ~um)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class FsWrite(Tool):
    name = "fs_write"
    description = ("Write a text file. mode: overwrite (default), append, or create (fails if it exists). "
                   "Creates parent folders. The old version is kept in quarantine so it can be undone. "
                   "To copy a file use fs_copy; never retype it.")
    parameters = params({
        "path": {"type": "string"},
        "content": {"type": "string"},
        "mode": {"type": "string", "enum": ["overwrite", "append", "create"], "default": "overwrite"},
    }, ["path", "content"])
    category = "files"
    timeout_s = 20
    priority = 4

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return _safe_tier(lambda: path_tier(resolve_path(args.get("path", ""), ctx), ctx, write=True))

    def plain(self, args: dict) -> str:
        mode = args.get("mode") or "overwrite"
        n = len(str(args.get("content", "")))
        verb = {"append": "Append", "create": "Create"}.get(mode, "Write")
        return f"{verb} {n} characters {'to' if mode != 'create' else 'as'} {args.get('path', '')}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return await asyncio.to_thread(self._write, args, ctx)

    def _write(self, args: dict, ctx: ToolContext) -> ToolResult:
        p = resolve_path(args["path"], ctx)
        if is_blocked(p, ctx):
            return blocked_result(p)
        mode = args.get("mode") or "overwrite"
        content: str = args["content"]
        exists = p.exists()
        if exists and p.is_dir():
            return ToolResult(ok=False, output=f"{p} is a folder", data={"error": "is_dir"})
        if exists and mode == "create":
            return ToolResult(ok=False, output=f"{p} already exists (mode=create). Use mode=overwrite or append.",
                              data={"error": "exists"})
        if not content and not exists and (str(args["path"]).endswith("/") or not (p.suffix or p.name.startswith("."))):
            # The model wanted a folder, made an empty file, and then moved photos on top of it (eval f07).
            return ToolResult(ok=False, output=f"That would make an empty file called {p.name}, not a folder. Folders make "
                              f"themselves: fs_move a file to \"{p.name}/\" and the folder is created around it.",
                              data={"error": "not_a_folder"})
        if mode == "append" and not exists and not p.parent.exists():
            # A mistyped folder: the line went into a new file somewhere else, and Timmy said "added" (eval f04).
            near = ctx.workspace / p.name
            return ToolResult(ok=False, output=f"There is no file {p} to add to, and no such folder. "
                              + (f"Did you mean {p.name}? That one is in the workspace: use the path \"{p.name}\"." if near.is_file()
                                 else "Check the path with fs_search."), data={"error": "not_found"})
        created_dirs: list[str] = []
        d = p.parent
        missing = []
        while not d.exists():
            missing.append(d)
            d = d.parent
        for m in reversed(missing):
            m.mkdir()
            created_dirs.append(str(m))

        backup: Path | None = None
        old_text = ""
        old_binary = False
        if exists:
            old_bytes = p.read_bytes()
            old_binary = is_binary(old_bytes[:TEXT_SNIFF])
            old_text = "" if old_binary else old_bytes.decode("utf-8", "replace")
            backup = quarantine(p, ctx)
        # "Append" with the whole old text typed again in front would have everything in it twice.
        again = old_text.count("\n") >= 2 and content.startswith(old_text)
        new_text = (old_text + content) if (mode == "append" and exists and not again) else content
        if mode == "append" and exists and old_binary:
            with open(p, "ab") as f:
                f.write(content.encode("utf-8"))
        else:
            _atomic_write(p, new_text.encode("utf-8"), p if exists else None)

        data: dict = {"path": str(p), "mode": mode, "bytes": len(new_text.encode("utf-8")),
                      "existed": exists, "created_dirs": created_dirs}
        if exists:
            data["backup"] = str(backup)
            data["diff"] = "(binary file; no diff)" if old_binary else unified_diff(old_text, new_text, p)
            undo = {"kind": "restore", "path": str(p), "backup": str(backup)}
            added = sum(1 for ln in data["diff"].splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in data["diff"].splitlines() if ln.startswith("-") and not ln.startswith("---"))
            out = (f"{'Appended to' if mode == 'append' else 'Overwrote'} {p} (+{added} -{removed} lines). "
                   f"Old copy saved in quarantine.")
            if data["diff"] and not old_binary:
                out += "\n" + short_diff(data["diff"])
        else:
            undo = {"kind": "remove_created", "path": str(p), "created_dirs": created_dirs}
            out = f"Created {p} ({data['bytes']} bytes)."
        return ToolResult(ok=True, output=out, undo=undo, data=data)


def short_diff(diff: str, limit: int = 1500) -> str:
    return diff if len(diff) <= limit else diff[:limit] + "\n[… rest of the diff is in data.diff …]"


# ---------------------------------------------------------------- fs_move

class FsMove(Tool):
    name = "fs_move"
    description = ("Move or rename a file or folder. If dst is a folder (existing, ending in '/', or a new "
                   "name without an extension while src has one), src goes inside it and the folder is created. "
                   "Won't replace an existing file unless overwrite=true (the old one goes to quarantine).")
    parameters = params({
        "src": {"type": "string"},
        "dst": {"type": "string"},
        "overwrite": {"type": "boolean", "default": False},
    }, ["src", "dst"])
    category = "files"
    timeout_s = 60
    priority = 11

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        def t() -> Tier:
            src = resolve_path(args.get("src", ""), ctx, follow=False)
            dst = resolve_path(args.get("dst", ""), ctx, follow=False)
            return max(path_tier(src, ctx, write=True), path_tier(dst, ctx, write=True))
        return _safe_tier(t)

    def plain(self, args: dict) -> str:
        s = f"Move {args.get('src', '')} to {args.get('dst', '')}"
        if args.get("overwrite"):
            s += ", replacing what is there (old copy kept in quarantine)"
        return s + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return await asyncio.to_thread(self._move, args, ctx)

    def _move(self, args: dict, ctx: ToolContext) -> ToolResult:
        src = resolve_path(args["src"], ctx, follow=False)
        dst = resolve_path(args["dst"], ctx, follow=False)
        for p in (src, dst):
            if is_blocked(p, ctx) or is_blocked(p.resolve(), ctx):
                return blocked_result(p)
        if not os.path.lexists(src):
            return ToolResult(ok=False, output=f"{src} does not exist", data={"error": "not_found"})
        if protected_root(src, ctx):
            return ToolResult(ok=False, output=f"Refused: moving {src} would move home, the workspace or Timmy's folder.",
                              data={"error": "protected"})
        raw_dst = str(args["dst"])
        looks_like_folder = (raw_dst.endswith("/") or
                             (not os.path.lexists(dst) and not dst.suffix and src.suffix and src.is_file()))
        if raw_dst.endswith("/") and os.path.lexists(dst) and not dst.is_dir():
            return ToolResult(ok=False, output=f"{dst} is a file, not a folder, so nothing can go inside it. Pick another "
                              "folder name.", data={"error": "not_a_folder"})      # overwrite=true must not eat the file either
        if looks_like_folder and not os.path.lexists(dst):
            if not ctx.dry_run:
                dst.mkdir(parents=True, exist_ok=True)
            else:
                return ToolResult(ok=True, output=f"[dry run] would create folder {dst} and move {src} into it.",
                                  data={"dry_run": True})
        if dst.is_dir() and not dst.is_symlink() and dst != src:
            dst = dst / src.name
            if is_blocked(dst, ctx):
                return blocked_result(dst)
        if dst == src:
            return ToolResult(ok=True, output=f"{src} is already there; nothing to do.", data={"noop": True})
        if is_under(dst, src):
            return ToolResult(ok=False, output="Can't move a folder inside itself.", data={"error": "into_self"})
        replaced: Path | None = None
        if os.path.lexists(dst):
            if not args.get("overwrite"):
                return ToolResult(ok=False, output=f"{dst} already exists. Pass overwrite=true to replace it "
                                                   f"(the old one goes to quarantine).", data={"error": "exists"})
            replaced = quarantine(dst, ctx, move=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        undo = {"kind": "move", "from": str(dst), "to": str(src),
                "restore": {"from": str(replaced), "to": str(dst)} if replaced else None}
        out = f"Moved {src} → {dst}."
        if replaced:
            out += " The file that was there is in quarantine."
        return ToolResult(ok=True, output=out, undo=undo,
                          data={"src": str(src), "dst": str(dst), "replaced": str(replaced) if replaced else None})


# ---------------------------------------------------------------- fs_copy

_MAY_HOLD_SIGN_INS = re.compile(r"cookies|web data|login data|logins\.json|key\d\.db", re.I)     # worth a closer look
_COMPARE_BYTES = 64 * 1024 * 1024       # up to this size a copied file is compared byte by byte, above it by size


def _contents(p: Path) -> dict[str, int]:
    """{relative path: size} of everything in p ("" is p itself); folders and links count as -1."""
    if not p.is_dir() or p.is_symlink():
        return {"": p.lstat().st_size}
    out = {"": -1}

    def stop(e: OSError) -> None:
        raise e
    for d, dirs, files in os.walk(p, onerror=stop):
        for n in dirs + files:
            f = Path(d) / n
            st = f.lstat()
            out[f.relative_to(p).as_posix()] = st.st_size if stat.S_ISREG(st.st_mode) else -1
    return out


def _discard(p: Path) -> None:
    """Remove our own half-made copy. A copy of a locked file is locked too."""
    if not os.path.lexists(p):
        return
    for f in [p, *(p.rglob("*") if p.is_dir() and not p.is_symlink() else [])]:
        try:
            os.chflags(f, 0, follow_symlinks=False)
        except OSError:
            pass
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p, ignore_errors=True)
    else:
        p.unlink(missing_ok=True)


class FsCopy(Tool):
    """Without this the model "copied" by reading a file and typing it again, or by typing something else (D-73)."""
    name = "fs_copy"
    description = ("Copy, duplicate or back up a file or folder, exactly, of any kind. If dst is a folder (existing, ending in "
                   "'/', or a new name without an extension while src has one), the copy goes inside it and the folder is created. "
                   "Won't replace an existing file unless overwrite=true (the old one goes to quarantine).")
    parameters = params({
        "src": {"type": "string"},
        "dst": {"type": "string"},
        "overwrite": {"type": "boolean", "default": False},
    }, ["src", "dst"])
    category = "files"
    timeout_s = 600
    priority = 12

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        def t() -> Tier:
            return max(path_tier(resolve_path(args.get("src", ""), ctx), ctx, write=False),
                       path_tier(resolve_path(args.get("dst", ""), ctx, follow=False), ctx, write=True))
        return _safe_tier(t)

    def plain(self, args: dict) -> str:
        s = f"Copy {args.get('src', '')} to {args.get('dst', '')}"
        if args.get("overwrite"):
            s += ", replacing what is there (old copy kept in quarantine)"
        return s + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        ready = await asyncio.to_thread(self._check, args, ctx)
        if isinstance(ready, ToolResult):
            return ready
        src, dst, had = ready
        made: list[Path] = []
        d = dst.parent
        while not d.exists():
            made.append(d)
            d = d.parent
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.parent / f".{dst.name[:80]}.{uuid.uuid4().hex[:8]}.timmy-tmp"
        done = False
        try:
            # Apple's cp keeps what Python's copy loses: Finder tags, and the "downloaded from the internet" mark that makes
            # macOS check a program. -c shares the data on the same disk, so even a big folder is instant.
            quick = ["-c"] if src.stat().st_dev == dst.parent.stat().st_dev else []
            why = await self._cp([*quick, "-pR"], src, tmp)
            if why and quick:
                _discard(tmp)
                why = await self._cp(["-pR"], src, tmp)
            if why:
                return ToolResult(ok=False, output=f"Couldn't copy {src}: {why}. Nothing was left behind.", data={"error": "copy_failed"})
            same = await asyncio.to_thread(self._same, src, tmp, had)
            if not same:
                return ToolResult(ok=False, output=f"{src} changed while it was being copied, so the copy was thrown away. Try again.",
                                  data={"error": "changed"})
            replaced = None
            if os.path.lexists(dst):
                if not args.get("overwrite"):        # it appeared while we were copying
                    return self._exists(dst)
                replaced = quarantine(dst, ctx, move=True)
            flags = tmp.lstat().st_flags
            if flags & (stat.UF_IMMUTABLE | stat.UF_APPEND):       # a locked file can't be renamed
                os.chflags(tmp, flags & ~(stat.UF_IMMUTABLE | stat.UF_APPEND))
            os.rename(tmp, dst)
            done = True
        finally:                 # also when you press Esc halfway
            if not done:
                _discard(tmp)
                for m in made:
                    try:
                        m.rmdir()
                    except OSError:
                        break
        size, files = sum(n for n in had.values() if n > 0), sum(n >= 0 for n in had.values())
        what = human_size(size) if "" in had and had[""] >= 0 else f"{files} file{'s' * (files != 1)}, {human_size(size)}"
        out = f"Copied {src} → {dst} ({what}; checked, it's the same)."
        if replaced:
            out += " The file that was there is in quarantine."
        undo = {"kind": "restore", "path": str(dst), "backup": str(replaced)} if replaced else \
               {"kind": "remove_created", "path": str(dst), "created_dirs": [str(m) for m in reversed(made)]}
        return ToolResult(ok=True, output=out, undo=undo,
                          data={"src": str(src), "dst": str(dst), "files": files, "bytes": size, "replaced": str(replaced) if replaced else None})

    @staticmethod
    def _exists(dst: Path) -> ToolResult:
        return ToolResult(ok=False, output=f"{dst} already exists. Pass overwrite=true to replace it (the old one goes to quarantine), "
                                           "or pick another name.", data={"error": "exists"})

    def _check(self, args: dict, ctx: ToolContext) -> ToolResult | tuple[Path, Path, dict[str, int]]:
        """Everything that can be known before copying: (src, dst, what's in src), or why not."""
        src = resolve_path(args["src"], ctx)                       # a link: what it points at is copied
        dst = resolve_path(args["dst"], ctx, follow=False)
        for p in (src, dst):
            if is_blocked(p, ctx) or is_blocked(p.resolve(), ctx):
                return blocked_result(p)
        if not src.exists():
            return ToolResult(ok=False, output=f"{src} does not exist", data={"error": "not_found"})
        if not (src.is_dir() or src.is_file()):
            return ToolResult(ok=False, output=f"{src} is not a file or a folder", data={"error": "not_a_file"})
        if src.is_dir() and protected_root(src, ctx) and src != workspace_of(ctx):
            return ToolResult(ok=False, output=f"Refused: {src} is your whole home folder or Timmy's own. Pick a folder inside it.",
                              data={"error": "protected"})
        raw_dst = str(args["dst"])
        if raw_dst.endswith("/") and os.path.lexists(dst) and not dst.is_dir():
            return ToolResult(ok=False, output=f"{dst} is a file, not a folder, so nothing can go inside it. Pick another "
                              "folder name.", data={"error": "not_a_folder"})
        new_folder = not os.path.lexists(dst) and (raw_dst.endswith("/") or (not dst.suffix and src.suffix and src.is_file()))
        if new_folder or dst.is_dir():
            dst = dst / src.name
            if is_blocked(dst, ctx):
                return blocked_result(dst)
        if dst == src or (dst.exists() and os.path.samefile(dst, src)):
            return ToolResult(ok=False, output=f"That is {src} itself. Give the copy another name or folder.", data={"error": "same_place"})
        if src.is_dir() and is_under(dst.resolve(), src):
            return ToolResult(ok=False, output="Can't copy a folder into itself.", data={"error": "into_self"})
        if os.path.lexists(dst) and not args.get("overwrite"):
            return self._exists(dst)
        try:
            had = _contents(src)
        except OSError as e:
            return ToolResult(ok=False, output=f"Can't read all of {src}: {e.strerror} ({e.filename})", data={"error": "unreadable"})
        for rel in had:
            if rel and _MAY_HOLD_SIGN_INS.search(rel.rsplit("/", 1)[-1]) and is_blocked(src / rel, ctx):
                return blocked_result(src / rel)
        there = dst.parent
        while not there.exists():
            there = there.parent
        size = sum(n for n in had.values() if n > 0)
        free = shutil.disk_usage(there).free
        if there.stat().st_dev != src.stat().st_dev and size > free:
            return ToolResult(ok=False, output=f"Not enough room: {human_size(size)} to copy, {human_size(free)} free there.",
                              data={"error": "no_space"})
        return src, dst, had

    @staticmethod
    async def _cp(flags: list[str], src: Path, tmp: Path) -> str | None:
        """None if it worked, else what cp said."""
        proc = await asyncio.create_subprocess_exec("/bin/cp", *flags, str(src), str(tmp), stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await proc.communicate()
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        return None if proc.returncode == 0 else (err.decode("utf-8", "replace").strip().splitlines() or ["cp failed"])[0][:300]

    @staticmethod
    def _same(src: Path, copy: Path, had: dict[str, int]) -> bool:
        if _contents(copy) != had or _contents(src) != had:
            return False
        return had[""] < 0 or had[""] > _COMPARE_BYTES or filecmp.cmp(src, copy, shallow=False)


# ---------------------------------------------------------------- fs_trash

def _trash_paths(args: dict) -> list[str]:
    out = [str(args["path"])] if args.get("path") else []
    if isinstance(args.get("paths"), list):
        out += [str(x) for x in args["paths"] if isinstance(x, str) and x]
    return list(dict.fromkeys(out))


class FsTrash(Tool):
    name = "fs_trash"
    description = ("Move files or folders to the macOS Trash (recoverable). Several at once: paths=[...] "
                   "(one question for all of them). There is no permanent delete tool.")
    parameters = params({"path": {"type": "string"},
                         "paths": {"type": "array", "items": {"type": "string"}}}, [])
    category = "files"
    timeout_s = 120
    priority = 10

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        tiers = [_safe_tier(lambda q=q: path_tier(resolve_path(q, ctx, follow=False), ctx, write=True))
                 for q in _trash_paths(args)] or [Tier.WIDE]
        return max(tiers)

    def plain(self, args: dict) -> str:
        ps = _trash_paths(args)
        if len(ps) <= 1:
            return f"Move {ps[0] if ps else ''} to the Trash."
        shown = "\n".join(f"• {q}" for q in ps[:25]) + (f"\n… and {len(ps) - 25} more" if len(ps) > 25 else "")
        return f"Move these {len(ps)} items to the Trash (recoverable):\n{shown}"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        ps = _trash_paths(args)
        if not ps:
            return ToolResult(ok=False, output="fs_trash needs path or paths", data={"error": "bad_args"})
        if len(ps) == 1:
            return await self._one(ps[0], ctx)
        results = [await self._one(q, ctx) for q in ps]
        moved = [r for r in results if r.ok]
        lines = [r.output for r in results]
        return ToolResult(ok=bool(moved), output=f"Moved {len(moved)} of {len(ps)} to the Trash.\n" + "\n".join(lines),
                          undo={"kind": "trash_many", "items": [r.undo for r in moved if r.undo]},
                          data={"moved": len(moved), "failed": len(ps) - len(moved),
                                "items": [r.data for r in results]})

    async def _one(self, path: str, ctx: ToolContext) -> ToolResult:
        p = resolve_path(path, ctx, follow=False)
        if is_blocked(p, ctx) or is_blocked(p.resolve(), ctx):
            return blocked_result(p)
        if not os.path.lexists(p):
            return ToolResult(ok=False, output=f"{p} does not exist", data={"error": "not_found"})
        if protected_root(p, ctx):
            return ToolResult(ok=False, output=f"Refused: trashing {p} would trash home, the workspace or Timmy's folder.",
                              data={"error": "protected"})
        override = tool_cfg(ctx.cfg).get("trash_dir")
        method = "finder"
        dest: Path | None = None
        err = ""
        if not override:
            script = (f"set a to (POSIX file {as_str(p)}) as alias\n"
                      f"tell application \"Finder\"\n  set t to delete a\n"
                      f"  return POSIX path of (t as alias)\nend tell")
            r = await run_osascript(script, timeout_s=20)
            if r["ok"] and not os.path.lexists(p):
                out = r["output"].strip()
                dest = Path(out.rstrip("/")) if out else None
            else:
                err = r["output"].strip()
        if dest is None and os.path.lexists(p):
            method = "fallback" if not override else "trash_dir"
            tdir = Path(os.path.expandvars(str(override))).expanduser() if override else Path.home() / ".Trash"
            tdir.mkdir(parents=True, exist_ok=True)
            dest = tdir / f"{p.name} {datetime.now():%H.%M.%S}"
            n = 1
            while os.path.lexists(dest):
                n += 1
                dest = tdir / f"{p.name} {datetime.now():%H.%M.%S} {n}"
            try:
                await asyncio.to_thread(shutil.move, str(p), str(dest))
            except OSError as e:
                return ToolResult(ok=False, output=f"Couldn't move {p} to the Trash: {e}"
                                                   + (f" (Finder said: {err})" if err else ""),
                                  data={"error": "trash_failed"})
        undo = {"kind": "trash", "from": str(p), "to": str(dest) if dest else None}
        return ToolResult(ok=True, output=f"Moved {p} to the Trash" + (f" ({dest})." if dest else "."),
                          undo=undo, data={"path": str(p), "trash_path": str(dest) if dest else None,
                                           "method": method})


# ---------------------------------------------------------------- fs_search

class FsSearch(Tool):
    name = "fs_search"
    description = ("Find files by name (kind=name, uses Spotlight) or by text inside them (kind=content). "
                   "root defaults to the workspace.")
    parameters = params({
        "query": {"type": "string", "description": "name part or glob (name), or text to find (content)"},
        "root": {"type": "string", "default": "."},
        "kind": {"type": "string", "enum": ["name", "content"], "default": "name"},
        "limit": {"type": "integer", "default": 50},
    }, ["query"])
    category = "files"
    timeout_s = 30
    priority = 7

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return _safe_tier(lambda: path_tier(resolve_path(args.get("root") or ".", ctx), ctx, write=False))

    def plain(self, args: dict) -> str:
        what = "files containing" if args.get("kind") == "content" else "files named like"
        return f"Search {args.get('root') or 'the workspace'} for {what} \"{short(args.get('query', ''), 60)}\"."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        root = resolve_path(args.get("root") or ".", ctx)
        if is_blocked(root, ctx):
            return blocked_result(root)
        if not root.is_dir():
            return ToolResult(ok=False, output=f"{root} is not a folder", data={"error": "not_dir"})
        limit = max(1, min(int(args.get("limit") or 50), 500))
        query = str(args["query"])
        if not query.strip():
            return ToolResult(ok=False, output="empty query", data={"error": "bad_args"})
        if args.get("kind") == "content":
            hits, note = await asyncio.to_thread(self._grep, query, root, limit, ctx)
            untrusted = not in_workspace(root, ctx)
            out = "\n".join(hits) if hits else f"No files under {root} contain \"{query}\"."
            if note:
                out += f"\n[{note}]"
            return ToolResult(ok=True, output=out, untrusted=untrusted, source=str(root),
                              data={"count": len(hits), "method": "grep"})
        method = "mdfind"
        paths = await self._mdfind(query, root, limit, ctx)
        note = ""
        if not paths:
            method = "walk"
            paths, note = await asyncio.to_thread(self._walk_names, query, root, limit, ctx)
        out = "\n".join(paths) if paths else f"Nothing under {root} is named like \"{query}\"."
        ws = workspace_of(ctx)
        if not paths and root != ws and not is_under(root, ws):
            # "my essays folder" is often in the workspace, and Spotlight doesn't know files made a moment ago
            near, _ = await asyncio.to_thread(self._walk_names, query, ws, 5, ctx)
            if near:
                out += " But the workspace has:\n" + "\n".join(near)
        if len(paths) >= limit:
            out += f"\n[stopped at {limit} results]"
        if note:
            out += f"\n[{note}]"
        return ToolResult(ok=True, output=out, data={"count": len(paths), "method": method, "paths": paths})

    async def _mdfind(self, query: str, root: Path, limit: int, ctx: ToolContext) -> list[str]:
        if any(c in query for c in "*?["):
            return []                                  # globs: walk does them properly
        if not Path("/usr/bin/mdfind").exists():
            return []
        from .shell import run_process, scrubbed_env
        try:
            r = await run_process(["/usr/bin/mdfind", "-onlyin", str(root), "-name", query],
                                  cwd=root, env=scrubbed_env(), timeout_s=10)
        except OSError:
            return []
        if r["timed_out"] or r["exit_code"] != 0:
            return []
        out = []
        for line in r["output"].splitlines():
            p = Path(line.strip())
            if not line.strip() or not p.is_absolute():
                continue
            if not is_under(p, root) or is_blocked(p, ctx) or not os.path.lexists(p):
                continue
            out.append(str(p))
            if len(out) >= limit:
                break
        return sorted(out)

    @staticmethod
    def _iter_files(root: Path, ctx: ToolContext, deadline: float):
        for dirpath, dirnames, filenames in os.walk(root):
            if time.monotonic() > deadline:
                return
            d = Path(dirpath)
            dirnames[:] = sorted(n for n in dirnames if n not in SKIP_DIRS and not is_blocked(d / n, ctx))
            yield d, dirnames, sorted(filenames)

    def _walk_names(self, query: str, root: Path, limit: int, ctx: ToolContext) -> tuple[list[str], str]:
        q = query.lower()
        glob = any(c in q for c in "*?[")
        deadline = time.monotonic() + SEARCH_TIME_CAP
        out: list[str] = []
        for d, dirnames, filenames in self._iter_files(root, ctx, deadline):
            for name in [*dirnames, *filenames]:
                n = name.lower()
                if (fnmatch.fnmatch(n, q) if glob else q in n):
                    p = d / name
                    if is_blocked(p, ctx):
                        continue
                    out.append(str(p))
                    if len(out) >= limit:
                        return out, ""
        note = "search stopped at the time limit" if time.monotonic() > deadline else ""
        return out, note

    def _grep(self, query: str, root: Path, limit: int, ctx: ToolContext) -> tuple[list[str], str]:
        q = query.lower()
        deadline = time.monotonic() + SEARCH_TIME_CAP
        read_total = 0
        hits: list[str] = []
        skipped_big = 0
        for d, _dirs, filenames in self._iter_files(root, ctx, deadline):
            for name in filenames:
                p = d / name
                try:
                    if p.is_symlink() or not p.is_file() or is_blocked(p, ctx):
                        continue
                    size = p.stat().st_size
                    if size > SEARCH_FILE_CAP:
                        skipped_big += 1
                        continue
                    raw = p.read_bytes()
                except OSError:
                    continue
                read_total += size
                if is_binary(raw[:TEXT_SNIFF]):
                    continue
                text = raw.decode("utf-8", "replace")
                if q not in text.lower():
                    continue
                for i, line in enumerate(text.splitlines(), 1):
                    if q in line.lower():
                        hits.append(f"{p}:{i}: {short(line.strip(), 200)}")
                        if len(hits) >= limit:
                            return hits, f"stopped at {limit} matches"
                if read_total > SEARCH_TOTAL_CAP or time.monotonic() > deadline:
                    return hits, "search stopped at the size/time limit"
        note = f"skipped {skipped_big} file(s) over {human_size(SEARCH_FILE_CAP)}" if skipped_big else ""
        return hits, note


__all__ = ["FsList", "FsRead", "FsWrite", "FsMove", "FsCopy", "FsTrash", "FsSearch", "resolve_path",
           "is_blocked", "path_tier", "quarantine", "in_workspace", "workspace_of"]
