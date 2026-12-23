"""open_app, open_url, clipboard_read, clipboard_write, system_info."""
from __future__ import annotations

import asyncio
import getpass
import os
import re
import platform
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import psutil

from ..defaults import Defaults, is_link
from ..models.memory import biggest_apps
from .base import Tier, Tool, ToolContext, ToolResult, cfg_home, params, short
from .fs import in_workspace, is_blocked
from .shell import run_process, scrubbed_env


async def _run(argv: list[str], *, timeout_s: float = 15, stdin: bytes | None = None, cwd: Path | None = None) -> dict:
    return await run_process(argv, cwd=cwd or Path.home(), env=scrubbed_env(), timeout_s=timeout_s,
                             stdin_data=stdin)


# ---------------------------------------------------------------- open_app / open_url

class OpenApp(Tool):
    name = "open_app"
    description = "Open a Mac app by name, e.g. \"Notes\" or \"Safari\" (in the background unless the user asked to see it)."
    parameters = params({"name": {"type": "string"}}, ["name"])
    category = "os"
    timeout_s = 20
    priority = 8

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return f"Open the app {args.get('name', '')}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        name = str(args["name"]).strip()
        if not name or name.startswith("-"):
            return ToolResult(ok=False, output="bad app name", data={"error": "bad_args"})
        from ..agent.focus import focus_of
        fo = focus_of(ctx)
        bg = fo is not None and not fo.wants(name)
        # the user's own names and default apps (Settings → Default apps); only this file's targets, never the model's
        asked, name = name, Defaults.load(cfg_home(ctx.cfg)).resolve(name, fo.request if fo else "")
        if fo is not None and name != asked:
            bg = bg and not fo.wants(name)
            if not bg:
                fo.keep(name)
        if is_link(name):
            r = await _run(["/usr/bin/open", *(["-g"] if bg else []), name], timeout_s=self.timeout_s)
            ok = r["exit_code"] == 0 and not r["timed_out"]
            return ToolResult(ok=ok, output=f"Opened {asked} ({short(name, 120)})." if ok else f"couldn't open {name}",
                              data={"exit_code": r["exit_code"]})
        r = await _run(["/usr/bin/open", *(["-g"] if bg else []), "-a", name], timeout_s=self.timeout_s)
        ok = r["exit_code"] == 0 and not r["timed_out"]
        if ok and fo is not None:
            fo.target = name
        out = f"Opened {name}{' in the background' if bg else ''}." if ok else (r["output"].strip() or f"couldn't open {name}")
        return ToolResult(ok=ok, output=out, data={"exit_code": r["exit_code"]})


def url_allowed(url: str, ctx: ToolContext) -> tuple[bool, str]:
    u = urlparse(url.strip())
    if u.scheme in ("http", "https") and u.netloc:
        return True, "web page"
    if u.scheme == "file":
        p = Path(unquote(u.path)).expanduser().resolve()
        if in_workspace(p, ctx) and not is_blocked(p, ctx):
            return True, "workspace file"
        return False, "file URLs are only allowed inside the workspace"
    return False, f"only http(s) and workspace file URLs can be opened (got {u.scheme or 'no scheme'!r})"


class OpenUrl(Tool):
    name = "open_url"
    description = "Open an http(s) URL in the default browser (or a file:// URL inside the workspace)."
    parameters = params({"url": {"type": "string"}}, ["url"])
    category = "os"
    timeout_s = 20
    priority = 19

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        try:
            return Tier.CONTAINED if url_allowed(str(args.get("url", "")), ctx)[0] else Tier.WIDE
        except Exception:
            return Tier.WIDE

    def plain(self, args: dict) -> str:
        return f"Open {short(args.get('url', ''), 100)} in the default browser."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        url = str(args["url"]).strip()
        ok, why = url_allowed(url, ctx)
        if not ok:
            return ToolResult(ok=False, output=f"Refused: {why}.", data={"error": "url_not_allowed"})
        from ..agent.focus import asked_to_open_something, focus_of
        fo = focus_of(ctx)
        bg = fo is not None and not asked_to_open_something(fo.request)
        browser = Defaults.load(cfg_home(ctx.cfg)).links if url.lower().startswith("http") else ""
        go = ["/usr/bin/open", *(["-g"] if bg else [])]
        r = await _run([*go, *(["-a", browser] if browser else []), url], timeout_s=self.timeout_s)
        if browser and r["exit_code"] != 0:          # that browser is gone: the Mac's default one still works
            r = await _run([*go, url], timeout_s=self.timeout_s)
        ok = r["exit_code"] == 0 and not r["timed_out"]
        return ToolResult(ok=ok, output=f"Opened {url}." if ok else (r["output"].strip() or "open failed"),
                          data={"exit_code": r["exit_code"]})


# ---------------------------------------------------------------- clipboard

class ClipboardRead(Tool):
    name = "clipboard_read"
    description = "Read the text on the clipboard."
    parameters = params({}, [])
    category = "os"
    timeout_s = 10
    priority = 17

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return "Read the clipboard."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        r = await _run(["/usr/bin/pbpaste"], timeout_s=self.timeout_s)
        if r["exit_code"] != 0:
            return ToolResult(ok=False, output=r["output"].strip() or "pbpaste failed")
        text = r["output"]
        return ToolResult(ok=True, output=text if text else "(the clipboard has no text)",
                          untrusted=True, source="clipboard", data={"chars": len(text)})


class ClipboardWrite(Tool):
    name = "clipboard_write"
    description = "Put text on the clipboard (replacing what is there)."
    parameters = params({"text": {"type": "string"}}, ["text"])
    category = "os"
    timeout_s = 10
    priority = 18

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return f"Copy \"{short(args.get('text', ''), 60)}\" to the clipboard."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        text = str(args["text"])
        r = await _run(["/usr/bin/pbcopy"], timeout_s=self.timeout_s, stdin=text.encode("utf-8"))
        ok = r["exit_code"] == 0
        return ToolResult(ok=ok, output=f"Copied {len(text)} characters to the clipboard." if ok
                          else (r["output"].strip() or "pbcopy failed"), data={"chars": len(text)})


# ---------------------------------------------------------------- system_info

def _gb(n: float) -> str:
    return f"{n / 1e9:.1f} GB"


def _battery() -> list[str]:
    b = psutil.sensors_battery()
    if b is None:
        return ["battery: none (desktop Mac?)"]
    s = f"battery: {b.percent:.0f}%, {'plugged in' if b.power_plugged else 'on battery'}"
    if not b.power_plugged and b.secsleft not in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN):
        s += f", about {b.secsleft // 3600}h{(b.secsleft % 3600) // 60:02d}m left"
    return [s]


def _memory() -> list[str]:
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    return [f"memory: {_gb(vm.total)} total, {_gb(vm.available)} available ({vm.percent:.0f}% used)",
            f"swap: {_gb(sw.used)} used of {_gb(sw.total)}",
            "using the most memory: " + ", ".join(f"{n} {_gb(b)}" for n, b in biggest_apps(6))]


def _cpu() -> list[str]:
    """The apps working hardest right now (helpers count with their app), measured over half a second."""
    procs = []
    for p in psutil.process_iter(["exe", "name"]):
        try:
            p.cpu_percent()
            procs.append(p)
        except psutil.Error:
            pass
    time.sleep(0.5)
    totals: dict[str, float] = {}
    for p in procs:
        try:
            m = re.search(r"/([^/]+)\.app/", p.info.get("exe") or "")
            name = m.group(1) if m else p.info.get("name") or "?"
            totals[name] = totals.get(name, 0) + p.cpu_percent()
        except psutil.Error:
            pass
    top = sorted(totals.items(), key=lambda kv: -kv[1])[:6]
    return [f"cpu: {psutil.cpu_count()} cores, 100% = one core. Working hardest: "
            + ", ".join(f"{n} {c:.0f}%" for n, c in top)]


def _disk() -> list[str]:
    out = []
    for mount in ("/System/Volumes/Data", "/"):
        try:
            du = psutil.disk_usage(mount)
        except OSError:
            continue
        out.append(f"disk {mount}: {_gb(du.free)} free of {_gb(du.total)} ({du.percent:.0f}% used)")
        break
    for part in psutil.disk_partitions(all=False):
        if part.mountpoint.startswith("/Volumes/"):
            try:
                du = psutil.disk_usage(part.mountpoint)
                out.append(f"disk {part.mountpoint}: {_gb(du.free)} free of {_gb(du.total)}")
            except OSError:
                pass
    return out


def running_apps() -> list[str]:
    """Names of the user's running .app bundles (main executables, not helpers)."""
    me = getpass.getuser()
    names: set[str] = set()
    for proc in psutil.process_iter(["exe", "username"]):
        try:
            exe = proc.info.get("exe") or ""
            if proc.info.get("username") not in (me, None):
                continue
        except (psutil.Error, OSError):
            continue
        if ".app/Contents/MacOS/" not in exe or exe.count(".app/") != 1:
            continue
        bundle = exe.split(".app/Contents/MacOS/")[0]
        names.add(os.path.basename(bundle))
    return sorted(names, key=str.lower)


def front_app() -> str | None:
    """Name of the frontmost app, via lsappinfo (no permission needed)."""
    import subprocess
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=3).stdout.strip()
        out = subprocess.run(["lsappinfo", "info", "-only", "name", asn], capture_output=True, text=True,
                             timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'"(?:LSDisplayName|name)"\s*=\s*"([^"]+)"', out)
    return m.group(1) if m else None


def _apps() -> list[str]:
    apps = running_apps()
    front = front_app()
    return ([f"front app: {front}"] if front else []) + [f"running apps ({len(apps)}): " + ", ".join(apps)]


def _os() -> list[str]:
    try:
        model = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.model"], capture_output=True, text=True,
                               timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        model = ""
    up = time.time() - psutil.boot_time()
    load = os.getloadavg()
    return [f"macOS {platform.mac_ver()[0] or platform.release()} on {platform.machine()}"
            + (f" ({model})" if model else ""),
            f"cpu: {psutil.cpu_count(logical=False)} cores / {psutil.cpu_count()} threads, "
            f"load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}",
            f"uptime: {int(up // 86400)}d {int(up % 86400 // 3600)}h {int(up % 3600 // 60)}m",
            f"appearance: {_appearance()}",
            f"computer name: {_run_out(['/usr/sbin/scutil', '--get', 'ComputerName']) or 'unknown'}"]


def _run_out(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _sound() -> list[str]:
    """Output volume (0-100) and mute, via Standard Additions (no permission needed)."""
    out = _run_out(["/usr/bin/osascript", "-e",
                    "set v to get volume settings\nreturn (output volume of v as text) & \",\" & (output muted of v as text)"])
    vol, _, muted = out.partition(",")
    if not vol:
        return ["sound: unknown"]
    return [f"sound: output volume {vol}%" + (" (muted)" if muted.strip() == "true" else "")]


def _appearance() -> str:
    """Dark or light mode (AppleInterfaceStyle is only set when dark)."""
    try:
        r = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True,
                           text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return "dark mode" if r.stdout.strip().lower() == "dark" else "light mode"


_SECTIONS = {"os": _os, "battery": _battery, "memory": _memory, "disk": _disk, "apps": _apps, "sound": _sound, "cpu": _cpu}
_ALONE = {"appearance": lambda: [f"appearance: {_appearance()}"]}   # part of "os" already, but asked for by name


class SystemInfo(Tool):
    name = "system_info"
    description = "Facts about this Mac: os, battery, memory (and which apps use the most), cpu (which apps work hardest), disk, running apps (including which app is in front), appearance (dark/light mode), computer name, sound volume, or all."
    parameters = params({
        "what": {"type": "string", "enum": ["all", "battery", "memory", "disk", "apps", "os", "sound", "cpu", "appearance"], "default": "all"},
    }, [])
    category = "os"
    timeout_s = 15
    priority = 21

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        what = args.get("what") or "all"
        return "Look up system information" + ("" if what == "all" else f" ({what})") + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        what = args.get("what") or "all"
        keys = list(_SECTIONS) if what == "all" else [what]

        def collect() -> tuple[list[str], dict]:
            lines: list[str] = []
            for k in keys:
                try:
                    lines += (_SECTIONS.get(k) or _ALONE[k])()
                except Exception as e:  # one broken probe shouldn't hide the others
                    lines.append(f"{k}: unavailable ({e})")
            return lines, {"sections": keys}

        lines, data = await asyncio.to_thread(collect)
        return ToolResult(ok=True, output="\n".join(lines), data=data)


__all__ = ["OpenApp", "OpenUrl", "ClipboardRead", "ClipboardWrite", "SystemInfo", "running_apps", "url_allowed"]
