"""How much memory things really use, measured the way Activity Monitor does.

Why not psutil's RSS? On Apple Silicon, model weights and the KV cache live in
GPU (Metal) buffers in unified memory. They show up in a process's
*phys_footprint* (what Activity Monitor's "Memory" column shows), not reliably in
RSS. We read phys_footprint with proc_pid_rusage from libproc. It was checked against
`footprint -p PID` on this Mac (2026-12-20): both said 14 MB for ollama.
"""
from __future__ import annotations

import ctypes
import re
import subprocess
from dataclasses import dataclass

import psutil

_libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
_RUSAGE_INFO_V4 = 4
# rusage_info_v4 = 16-byte uuid (2 u64 slots) followed by u64 fields.
_SLOT_FOOTPRINT = 2 + 7
_SLOT_LIFETIME_MAX = 2 + 28


@dataclass
class Footprint:
    current: int   # bytes
    peak: int      # bytes, lifetime max


def footprint(pid: int) -> Footprint | None:
    buf = (ctypes.c_uint64 * 64)()
    if _libproc.proc_pid_rusage(pid, _RUSAGE_INFO_V4, ctypes.byref(buf)) != 0:
        return None
    return Footprint(int(buf[_SLOT_FOOTPRINT]), int(buf[_SLOT_LIFETIME_MAX]))


def tree_footprint(pid: int) -> int:
    """Footprint of a process and all its children, in bytes."""
    total = 0
    try:
        procs = [psutil.Process(pid), *psutil.Process(pid).children(recursive=True)]
    except psutil.NoSuchProcess:
        return 0
    for p in procs:
        fp = footprint(p.pid)
        if fp:
            total += fp.current
    return total


# Other local-LLM apps that can quietly hold GBs (D-02: llama.cpp can't see them).
_FOREIGN = re.compile(r"(ollama|LM Studio|llama-server|mlx_lm|mlx_vlm|lms)", re.I)


def foreign_llm_footprint(exclude_pids: set[int] = frozenset()) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        if p.info["pid"] in exclude_pids:
            continue
        label = p.info["name"] or ""
        cmd = " ".join(p.info["cmdline"] or [])
        if _FOREIGN.search(label) or _FOREIGN.search(cmd):
            fp = footprint(p.info["pid"])
            if fp and fp.current > 50 * 2**20:
                out[f"{label}[{p.info['pid']}]"] = fp.current
    return out


def system_available() -> int:
    """Bytes macOS could hand out right now without swapping much."""
    return psutil.virtual_memory().available


def pressure() -> dict[str, float]:
    """How hard macOS is already working for memory.
    level: 1 normal, 2 warning, 4 critical (kern.memorystatus_vm_pressure_level).
    disk_free: bytes free where swap lives; macOS grows swap there when compressing isn't enough."""
    level = 1
    try:
        out = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        level = int(out or 1)
    except Exception:
        pass
    try:
        disk = psutil.disk_usage("/System/Volumes/VM").free
    except OSError:
        disk = 0
    return {"level": level, "disk_free": disk}


def biggest_apps(n: int = 3) -> list[tuple[str, int]]:
    """The apps using the most memory (helpers counted with their app), as (name, bytes)."""
    totals: dict[str, int] = {}
    for p in psutil.process_iter(["pid", "exe"]):
        m = re.search(r"/([^/]+)\.app/", p.info.get("exe") or "")   # the outermost bundle owns its helpers
        fp = footprint(p.info["pid"]) if m else None
        if m and fp:
            totals[m.group(1)] = totals.get(m.group(1), 0) + fp.current
    return sorted(totals.items(), key=lambda kv: -kv[1])[:n]


def low_power_or_hot() -> dict[str, bool]:
    """Cheap checks for 'go easy' mode: Low Power Mode and thermal throttling."""
    lpm = hot = False
    try:
        out = subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=3).stdout
        lpm = bool(re.search(r"lowpowermode\s+1", out))
        therm = subprocess.run(["pmset", "-g", "therm"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", therm)
        hot = bool(m and int(m.group(1)) < 100)
    except (OSError, subprocess.SubprocessError):
        pass
    return {"low_power": lpm, "thermal_throttled": hot}


def gb(n: int | float) -> str:
    return f"{n / 1e9:.2f} GB"
