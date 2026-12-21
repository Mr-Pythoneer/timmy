"""Tool, ToolContext and ToolResult: the shapes every Timmy tool shares.

Contract: docs/phase2-contracts.md, section "Tools".

A tool subclass sets its class attributes (name, description, parameters,
category, timeout_s, output_cap), implements ``tier_hint``, ``plain`` and
``_run``. The base ``run`` does the shared work around ``_run``: argument
checking, dry runs, the timeout, turning exceptions into ``ok=False`` results
and the head+tail output cap.
"""
from __future__ import annotations

import asyncio
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:  # the safety module owns Tier; this fallback only covers the time before it exists
    from timmy_core.safety.policy import Tier  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover - depends on build order
    class Tier(IntEnum):  # type: ignore[no-redef]
        READ = 0
        CONTAINED = 1
        WIDE = 2
        DANGEROUS = 3

if TYPE_CHECKING:  # pragma: no cover
    from timmy_core.config import Config


# ---------------------------------------------------------------- context/result

@dataclass
class ToolContext:
    cfg: "Config"
    policy: Any                      # timmy_core.safety.policy.Policy
    audit: Any                       # timmy_core.safety.audit.AuditLog
    workspace: Path
    dry_run: bool = False
    bridge: Any = None               # timmy_core.bridge.client.BridgeClient | None
    session: str = ""
    # Not in the contract: lets tests (and later the CLI) move the quarantine.
    # Order: this field -> cfg tools.quarantine_dir -> <cfg.home>/quarantine.
    quarantine_root: Path | None = None
    # Phase 3: per-session shared objects, e.g. extras["browser"] = BrowserSession.
    extras: dict = field(default_factory=dict)

    def quarantine_dir(self) -> Path:
        if self.quarantine_root is not None:
            return Path(self.quarantine_root)
        q = tool_cfg(self.cfg).get("quarantine_dir")
        if q:
            return Path(os.path.expandvars(str(q))).expanduser()
        return cfg_home(self.cfg) / "quarantine"


@dataclass
class ToolResult:
    ok: bool
    output: str
    untrusted: bool = False
    source: str | None = None
    undo: dict | None = None
    data: dict | None = None


# ---------------------------------------------------------------- helpers

def cfg_data(cfg: Any) -> dict:
    return getattr(cfg, "data", None) or {}


def tool_cfg(cfg: Any) -> dict:
    return cfg_data(cfg).get("tools") or {}


def cfg_home(cfg: Any) -> Path:
    try:
        return Path(cfg.home)
    except Exception:
        return Path("~/.timmy").expanduser()


def truncate(text: str, cap: int) -> str:
    """Keep the head and tail of ``text`` so the result is about ``cap`` chars."""
    if cap <= 0 or len(text) <= cap:
        return text
    cut = len(text) - cap
    note = f"\n[… {cut} chars cut …]\n"
    keep = max(cap - len(note), 0)
    head = (keep * 3) // 5
    tail = keep - head
    # report the true number of characters left out
    cut = len(text) - head - tail
    note = f"\n[… {cut} chars cut …]\n"
    return text[:head] + note + (text[-tail:] if tail else "")


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "array": list, "object": dict}


def _coerce(value: Any, typ: str) -> Any:
    """Small models often send "5" for 5 or "true" for True; accept that."""
    if typ == "integer" and isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    if typ == "integer" and isinstance(value, float) and value.is_integer():
        return int(value)
    if typ == "number" and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    if typ == "boolean" and isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if typ == "array" and isinstance(value, str):
        return [value]
    return value


def check_args(schema: dict, args: dict | None) -> tuple[dict, str | None]:
    """Return (clean args, error). Unknown keys are dropped; defaults filled in."""
    args = dict(args or {})
    props: dict = schema.get("properties", {})
    out: dict = {}
    for name, spec in props.items():
        if name not in args or args[name] is None:
            if "default" in spec:
                out[name] = spec["default"]
            continue
        v = args[name]
        typ = spec.get("type")
        if isinstance(typ, str) and typ in _TYPES:
            v = _coerce(v, typ)
            ok = isinstance(v, _TYPES[typ]) and not (typ in ("integer", "number") and isinstance(v, bool))
            if not ok:
                return args, f"argument {name!r} should be a {typ}, got {type(v).__name__}"
        if "enum" in spec and v not in spec["enum"]:
            return args, f"argument {name!r} must be one of {spec['enum']}, got {v!r}"
        out[name] = v
    for name in schema.get("required", []):
        if name not in out:
            return args, f"missing required argument {name!r}"
    return out, None


# ---------------------------------------------------------------- Tool

class Tool(ABC):
    name: str = ""
    description: str = ""
    parameters: dict = {"type": "object", "properties": {}, "required": []}
    category: str = "os"            # "os" | "files" | "ui" | "web" | "meta"
    timeout_s: float = 30
    output_cap: int = 8000
    priority: int = 50              # lower = offered first by tools_for()

    # ---- contract surface
    @abstractmethod
    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier: ...

    @abstractmethod
    def plain(self, args: dict) -> str: ...

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}

    async def run(self, args: dict, ctx: ToolContext) -> ToolResult:
        clean, err = check_args(self.parameters, args)
        if err:
            return ToolResult(ok=False, output=f"{self.name}: {err}", data={"error": "bad_args"})
        if ctx.dry_run:
            return ToolResult(ok=True, output=f"[dry run] would {self._plain_safe(clean)} (nothing was done)",
                              data={"dry_run": True, "args": clean})
        limit = self.run_timeout(clean)
        try:
            res = await asyncio.wait_for(self._run(clean, ctx), timeout=limit + 10)
        except asyncio.TimeoutError:
            return ToolResult(ok=False, output=f"{self.name} timed out after {limit:.0f} s",
                              data={"error": "timeout"})
        except Exception as e:  # a tool bug must not kill the agent loop
            return ToolResult(ok=False, output=f"{self.name} failed: {type(e).__name__}: {e}",
                              data={"error": "exception", "type": type(e).__name__})
        res.output = truncate(res.output or "", self.output_cap)
        return res

    # ---- for subclasses
    @abstractmethod
    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult: ...

    def run_timeout(self, args: dict) -> float:
        return float(self.timeout_s)

    def _plain_safe(self, args: dict) -> str:
        try:
            s = self.plain(args)
        except Exception:
            s = f"run {self.name}"
        s = s.rstrip(".")
        return s[:1].lower() + s[1:] if s else f"run {self.name}"


def short(s: Any, n: int = 80) -> str:
    s = str(s).replace("\n", " ⏎ ")
    return s if len(s) <= n else s[: n - 1] + "…"


def params(properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties, "required": required or []}


__all__ = ["Tier", "Tool", "ToolContext", "ToolResult", "truncate", "check_args",
           "params", "short", "tool_cfg", "cfg_home", "cfg_data"]
