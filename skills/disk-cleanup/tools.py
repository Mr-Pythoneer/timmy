"""disk_scan: find leftover app folders and regenerable junk (Tier 0: names and sizes only).

Never reads file contents, never follows symlinks, and skips every folder the policy protects (browser
profiles, cookie stores, keychains, mail, messages…) without even sizing it. Deleting is a separate step
(fs_trash, which asks the user for anything under ~/Library).

Orphan rule (conservative): a folder named like a bundle id (com.vendor.App) whose bundle id isn't installed,
isn't Apple's, and whose vendor has no installed app at all is "likely"; one whose vendor still has an
installed app is skipped (helpers and shared data). A plain-named folder that matches no installed app, no
Homebrew package and no command on PATH is "maybe". Caches are listed separately: always safe to remove,
the app rebuilds them.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import time
from pathlib import Path

from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, params

HOME = Path.home()
LIB = HOME / "Library"
APP_DIRS = [Path("/Applications"), Path("/System/Applications"), Path("/System/Applications/Utilities"),
            HOME / "Applications", Path("/Applications/Utilities"), Path("/System/Library/CoreServices")]
ORPHAN_PLACES = ["Application Support", "Containers", "Preferences", "Saved Application State",
                 "HTTPStorages", "WebKit", "Logs", "Caches"]
_BUNDLE = re.compile(r"^([a-z0-9-]+\.[a-z0-9-]+)(\.[A-Za-z0-9_.-]+)+$", re.I)
_SAFE_PREFIXES = ("com.apple.", "group.com.apple.", "apple", "com.microsoft.office", "ubiquity", "cloudkit",
                  "familycircled", "knowledge", "callhistory", "addressbook", "mobile", "dock", "icloud")
_GENERIC = {"crashreporter", "diagnosticreports", "fontcollections", "keyboard", "spelling", "sync", "audio",
            "colorsync", "assistant", "assistants", "pictures", "metadata", "shared", "default", "temp", "tmp",
            "cloudstorage", "fileprovider", "networkservices", "dock", "accounts", "voicetrigger", "ckpersistence",
            "caches", "geoservices", "com", "homebrew", "pip", "python", "node", "nodejs"}
# folder vendor -> installed apps that use it (a folder is in use if any of these is installed)
VENDOR_APPS = {"mozilla": ["zen", "firefox", "thunderbird"], "jetbrains": ["pycharm", "intellij", "webstorm", "clion",
               "goland", "rider", "datagrip"], "google": ["googlechrome", "chrome"], "microsoft": ["microsoftword",
               "microsoftexcel", "microsoftteams", "microsoftoutlook", "onedrive", "visualstudiocode"],
               "code": ["visualstudiocode"], "blackmagicdesign": ["davinciresolve"], "steam": ["steam"],
               "minecraft": ["prismlauncher", "minecraft"]}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def installed() -> tuple[set[str], set[str], set[str]]:
    """(bundle ids, vendor prefixes like com.hnc, normalized names) of installed apps, Homebrew and PATH."""
    ids, vendors, names = set(), set(), set()
    for d in APP_DIRS:
        if not d.is_dir():
            continue
        for app in d.glob("*.app"):
            names.add(_norm(app.stem))
            try:
                with open(app / "Contents" / "Info.plist", "rb") as f:
                    pl = plistlib.load(f)
            except Exception:
                continue
            bid = str(pl.get("CFBundleIdentifier") or "").lower()
            if bid:
                ids.add(bid)
                parts = bid.split(".")
                if len(parts) >= 2:
                    vendors.add(".".join(parts[:2]))
            for k in ("CFBundleName", "CFBundleDisplayName", "CFBundleExecutable"):
                if pl.get(k):
                    names.add(_norm(str(pl[k])))
    brew = shutil.which("brew")
    if brew:
        for args in (["list", "--formula", "-1"], ["list", "--cask", "-1"]):
            try:
                out = subprocess.run([brew, *args], capture_output=True, text=True, timeout=20).stdout
                names.update(_norm(x) for x in out.split())
            except Exception:
                pass
    for d in os.environ.get("PATH", "").split(":") + [str(HOME / ".local/bin"), "/opt/homebrew/bin"]:
        try:
            names.update(_norm(x) for x in os.listdir(d))
        except OSError:
            pass
    return ids, vendors, {n for n in names if len(n) >= 3}


def du_mb(p: Path, timeout: float = 20) -> float:
    try:
        out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True, timeout=timeout).stdout
        return int(out.split()[0]) / 1024 if out.strip() else 0.0
    except Exception:
        return -1.0


def _blocked(p: Path, ctx: ToolContext) -> bool:
    from timmy_core.tools.fs import is_blocked
    try:
        return is_blocked(p, ctx)
    except Exception:
        return True


def orphan_reason(name: str, ids: set[str], vendors: set[str], names: set[str]) -> tuple[str, str] | None:
    base = re.sub(r"\.(plist|savedState|binarycookies)$", "", name, flags=re.I)
    low = base.lower()
    if low.startswith(_SAFE_PREFIXES) or _norm(base) in _GENERIC or low.startswith("."):
        return None
    m = _BUNDLE.match(base)
    if m:
        if low in ids or any(i.startswith(low + ".") or low.startswith(i + ".") for i in ids):
            return None
        if m.group(1).lower() in vendors:
            return None                    # the vendor still has an app here: helpers, shared data
        last = _norm(base.split(".")[-1])
        if last in names:
            return None
        return ("likely", f"{base} isn't installed and nothing else from {m.group(1)} is")
    n = _norm(base)
    if len(n) < 4 or n in names or any(n in x or x in n for x in names if len(x) >= 5):
        return None
    if any(len(x) >= 4 and (n.startswith(x) or x.startswith(n)) for x in names):
        return None          # AnkiProgramFiles / Anki2 belong to Anki
    if any(a in names for a in VENDOR_APPS.get(n, [])):
        return None
    return ("maybe", f"no installed app, Homebrew package or command is called {base!r}")


class DiskScan(Tool):
    name = "disk_scan"
    category = "files"
    description = ("Find leftover folders of uninstalled apps and regenerable junk (caches, old installers, "
                   "Xcode build data, logs), with sizes. Read-only: names and sizes, never contents.")
    parameters = params({"what": {"type": "string", "enum": ["orphans", "junk", "all"], "default": "all"},
                         "min_mb": {"type": "number", "default": 50}}, [])
    timeout_s = 240
    output_cap = 9000

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        return f"Scan the disk for {args.get('what') or 'all'} (names and sizes only)."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        import asyncio
        return await asyncio.to_thread(self._scan, args, ctx)

    def _scan(self, args: dict, ctx: ToolContext) -> ToolResult:
        what = args.get("what") or "all"
        min_mb = float(args.get("min_mb") or 50)
        t0 = time.monotonic()
        lines, total, skipped = [], 0.0, 0
        items = []
        if what in ("orphans", "all"):
            ids, vendors, names = installed()
            orphans = []
            for place in ORPHAN_PLACES:
                root = LIB / place
                try:
                    entries = list(root.iterdir())
                except OSError:
                    continue
                for e in entries:
                    if e.is_symlink():
                        continue
                    r = orphan_reason(e.name, ids, vendors, names)
                    if r is None:
                        continue
                    if _blocked(e, ctx):
                        skipped += 1
                        continue
                    mb = du_mb(e)
                    if mb < (1 if place == "Preferences" else min_mb / 10):
                        continue
                    orphans.append((r[0], mb, e, r[1]))
            orphans.sort(key=lambda x: (x[0] != "likely", -x[1]))
            lines.append(f"LEFTOVERS OF APPS THAT AREN'T INSTALLED ({len(orphans)}):")
            for conf, mb, p, why in orphans[:40]:
                lines.append(f"- [{conf}] {mb:,.0f} MB  {p}  ({why})")
                items.append({"path": str(p), "mb": round(mb, 1), "kind": "orphan", "confidence": conf})
                total += max(mb, 0)
        if what in ("junk", "all"):
            junk = []
            cache_root = LIB / "Caches"
            try:
                for e in cache_root.iterdir():
                    if e.is_symlink() or _blocked(e, ctx):
                        continue
                    mb = du_mb(e)
                    if mb >= min_mb:
                        junk.append((mb, e, "cache: the app rebuilds it"))
            except OSError:
                pass
            for p, why in [(LIB / "Developer/Xcode/DerivedData", "Xcode build data: rebuilt on next build"),
                           (LIB / "Developer/Xcode/iOS DeviceSupport", "Xcode device symbols: re-downloaded when needed"),
                           (LIB / "Developer/CoreSimulator/Caches", "Simulator caches"),
                           (HOME / ".npm/_cacache", "npm cache"), (HOME / ".cache/uv", "uv cache"),
                           (HOME / ".gradle/caches", "Gradle cache"), (LIB / "Logs", "log files")]:
                if p.exists() and not _blocked(p, ctx):
                    mb = du_mb(p)
                    if mb >= min_mb:
                        junk.append((mb, p, why))
            cutoff = time.time() - 30 * 86400
            dl = HOME / "Downloads"
            try:
                for e in dl.iterdir():
                    if e.suffix.lower() in (".dmg", ".pkg", ".iso", ".img", ".zip", ".xip") and not e.is_symlink():
                        st = e.stat()
                        mb = st.st_size / 1048576 if e.is_file() else du_mb(e)
                        if mb >= min_mb and st.st_mtime < cutoff:
                            age = int((time.time() - st.st_mtime) / 86400)
                            junk.append((mb, e, f"installer/disk image, {age} days old"))
            except OSError:
                pass
            junk.sort(key=lambda x: -x[0])
            lines.append(f"\nJUNK THAT CAN GO ({len(junk)}):")
            for mb, p, why in junk[:40]:
                lines.append(f"- {mb:,.0f} MB  {p}  ({why})")
                items.append({"path": str(p), "mb": round(mb, 1), "kind": "junk"})
                total += mb
            trash = HOME / ".Trash"
            tmb = du_mb(trash) if trash.exists() else 0
            if tmb > 0:
                lines.append(f"\n(The Trash already holds {tmb:,.0f} MB; emptying it is permanent, so only the user does that.)")
        try:
            st = os.statvfs(str(HOME))
            free = st.f_bavail * st.f_frsize / 1e9
            lines.insert(0, f"Free space: {free:,.1f} GB. Found about {total / 1024:,.1f} GB to review "
                            f"(scan took {time.monotonic() - t0:.0f} s; {skipped} protected folder(s) skipped unseen).")
        except OSError:
            pass
        lines.append("\nNext: show the user this list and ask which to remove (needs_user). Remove with fs_trash "
                     "(recoverable). Never empty the Trash. 'maybe' items need the user's say-so one by one.")
        return ToolResult(ok=True, output="\n".join(lines), data={"items": items, "total_mb": round(total, 1)})
