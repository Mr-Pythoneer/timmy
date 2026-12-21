"""MCP servers as skill drawers: start on activation, wrap each tool, stop after.

API used (checked against the installed ``mcp`` 2.4.0, not from memory):

- ``mcp.StdioServerParameters(command, args, env, cwd)``: ``env`` is merged over
  ``mcp.client.stdio.get_default_environment()``, which passes on only a short
  safe list (HOME, PATH, USER, …), not Timmy's whole environment.
- ``mcp.client.stdio.stdio_client(params, errlog=file)``: spawns the server; its
  stderr goes to ``~/.timmy/logs/mcp-<skill>.log`` instead of our terminal.
- ``mcp.Client(transport, read_timeout_seconds=…)``: an async context manager.
  ``__aenter__`` negotiates the protocol (``server/discover``, falling back to the
  old ``initialize`` handshake).
- ``await client.list_tools()`` → ``ListToolsResult(tools=[Tool(name, description,
  input_schema)], next_cursor)``.
- ``await client.call_tool(name, arguments, read_timeout_seconds=…)`` →
  ``CallToolResult(content=[TextContent(text)…], structured_content, is_error)``.
- ``mcp.server.fastmcp`` is gone in 2.x: FastMCP is ``mcp.server.mcpserver.MCPServer``
  (used by the mcp-demo skill's server).

Lifetime: the client context is held open by one background task per server
(anyio cancel scopes must be entered and left in the same task), so tool calls
from the agent loop can come from any task. The holder exits when ``stop()`` is
called (end of ``Agent.run``) or after ``idle_s`` with no calls; a later call
starts the server again.

Every call goes through the agent loop, so ``Policy.decide`` sees it like any
other tool. The tier comes from the skill's ``tier_map``, else ``default_tier``;
the policy may raise it, never lower it. Results are always untrusted.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from ..tools.base import Tier, Tool, ToolContext, ToolResult, short
from .catalog import McpSpec

MAX_TOOLS = 32          # a server offering more is cut here (the loop shows at most 10 anyway)
NAME_LIMIT = 64         # OpenAI-style function names


def mcp_available() -> str | None:
    """None if the mcp package can be imported, else why not."""
    try:
        import mcp  # noqa: F401
        from mcp.client.stdio import stdio_client  # noqa: F401
    except Exception as e:  # pragma: no cover - depends on the install
        return f"the mcp package isn't installed ({type(e).__name__}: {e}); run uv sync --group tools"
    return None


def _expand(value: str, skill_dir: Path) -> str:
    return (value.replace("{python}", sys.executable)
            .replace("{skill_dir}", str(skill_dir)))


class McpServer:
    """One stdio MCP server for one skill."""

    def __init__(self, skill: str, spec: McpSpec, skill_dir: Path, *, log_dir: Path | None = None,
                 idle_s: float = 120, start_timeout_s: float = 20, call_timeout_s: float = 60):
        self.skill, self.spec, self.skill_dir = skill, spec, Path(skill_dir)
        self.log_path = (Path(log_dir) if log_dir else Path("~/.timmy/logs").expanduser()) / f"mcp-{skill}.log"
        self.idle_s, self.start_timeout_s, self.call_timeout_s = float(idle_s), start_timeout_s, call_timeout_s
        self._client: Any = None
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._error: BaseException | None = None
        self._last_used = time.monotonic()
        self._busy = 0
        self._lock = asyncio.Lock()
        self.starts = 0

    @property
    def running(self) -> bool:
        return self._client is not None and self._task is not None and not self._task.done()

    def params(self) -> Any:
        from mcp import StdioServerParameters
        return StdioServerParameters(
            command=_expand(self.spec.command, self.skill_dir),
            args=[_expand(a, self.skill_dir) for a in self.spec.args],
            env={k: _expand(v, self.skill_dir) for k, v in self.spec.env.items()} or None,
            cwd=str(self.skill_dir))

    async def _hold(self) -> None:
        from mcp import Client
        from mcp.client.stdio import stdio_client
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as errlog:
                errlog.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} start {self.skill}\n")
                errlog.flush()
                async with Client(stdio_client(self.params(), errlog=errlog),
                                  read_timeout_seconds=self.call_timeout_s) as client:
                    self._client = client
                    self._last_used = time.monotonic()     # the idle clock starts once it's up
                    self._ready.set()
                    while not self._stop.is_set():
                        idle = time.monotonic() - self._last_used
                        if self._busy == 0 and idle >= self.idle_s:
                            break
                        try:
                            await asyncio.wait_for(self._stop.wait(), timeout=max(0.2, self.idle_s - idle))
                        except asyncio.TimeoutError:
                            pass
        except asyncio.CancelledError:
            raise
        except BaseException as e:  # noqa: BLE001 - reported to whoever waits on start()
            self._error = e
        finally:
            self._client = None
            self._ready.set()

    async def start(self) -> None:
        """Start the server if it isn't running. Raises RuntimeError with a plain reason on failure."""
        async with self._lock:
            if self.running:
                return
            why = mcp_available()
            if why:
                raise RuntimeError(why)
            self._ready = asyncio.Event()
            self._stop = asyncio.Event()
            self._error = None
            self._last_used = time.monotonic()
            self._task = asyncio.create_task(self._hold(), name=f"mcp-{self.skill}")
            self.starts += 1
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=self.start_timeout_s)
            except asyncio.TimeoutError:
                await self.stop()
                raise RuntimeError(f"the {self.skill} MCP server didn't answer within "
                                   f"{self.start_timeout_s:.0f} s") from None
            if self._client is None:
                err = self._error
                await self.stop()
                raise RuntimeError(f"the {self.skill} MCP server failed to start: {_why(err)} "
                                   f"(log: {self.log_path})")

    async def list_tools(self) -> list[Any]:
        await self.start()
        out: list[Any] = []
        cursor = None
        self._busy += 1
        try:
            for _ in range(10):
                res = await self._client.list_tools(cursor=cursor)
                out.extend(res.tools)
                cursor = getattr(res, "next_cursor", None)
                if not cursor or len(out) >= MAX_TOOLS:
                    break
        finally:
            self._busy -= 1
            self._last_used = time.monotonic()
        return out[:MAX_TOOLS]

    async def call(self, tool: str, args: dict) -> ToolResult:
        source = f"mcp:{self.skill}/{tool}"
        try:
            await self.start()
        except RuntimeError as e:
            return ToolResult(ok=False, output=str(e), data={"error": "mcp_start"})
        self._busy += 1
        self._last_used = time.monotonic()
        try:
            res = await self._client.call_tool(tool, args, read_timeout_seconds=self.call_timeout_s)
        except Exception as e:  # noqa: BLE001 - protocol errors, timeouts, a dead server
            return ToolResult(ok=False, output=f"{tool} (MCP) failed: {_why(e)}", untrusted=True, source=source,
                              data={"error": "mcp_call"})
        finally:
            self._busy -= 1
            self._last_used = time.monotonic()
        text = content_text(res)
        return ToolResult(ok=not bool(getattr(res, "is_error", False)), output=text, untrusted=True,
                          source=source, data={"mcp": {"skill": self.skill, "tool": tool}})

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
        self._client = None


def _why(e: BaseException | None) -> str:
    if e is None:
        return "unknown error"
    if isinstance(e, BaseExceptionGroup) and e.exceptions:
        return _why(e.exceptions[0])
    return f"{type(e).__name__}: {e}"[:300]


def content_text(res: Any) -> str:
    """Flatten a CallToolResult into text for the model."""
    parts: list[str] = []
    for block in getattr(res, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            parts.append(str(getattr(block, "text", "")))
        elif kind == "resource":
            r = getattr(block, "resource", None)
            parts.append(str(getattr(r, "text", None) or f"[resource {getattr(r, 'uri', '')}]"))
        elif kind == "resource_link":
            parts.append(f"[link {getattr(block, 'uri', '')}]")
        else:
            parts.append(f"[{kind or 'unknown'} content]")
    sc = getattr(res, "structured_content", None)
    if not parts and sc is not None:
        parts.append(json.dumps(sc, ensure_ascii=False, default=str))
    return "\n".join(parts) if parts else "(no output)"


def _clean_schema(schema: Any) -> dict:
    """The server's input schema, made safe for the tool list: an object, no titles."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return {"type": "object", "properties": {}, "required": []}

    def strip(x: Any) -> Any:
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in ("title", "$schema")}
        if isinstance(x, list):
            return [strip(v) for v in x]
        return x

    out = strip(schema)
    out.setdefault("properties", {})
    out["required"] = [r for r in out.get("required", []) if r in out["properties"]]
    return out


def tool_name(skill: str, tool: str) -> str:
    name = f"mcp__{skill}__{tool}"
    return name if len(name) <= NAME_LIMIT else name[:NAME_LIMIT]


class McpTool(Tool):
    """One MCP server tool, as Timmy sees it: ``mcp__<skill>__<tool>``."""
    category = "skill"
    output_cap = 6000

    def __init__(self, server: McpServer, definition: Any):
        self.server = server
        self.remote = str(getattr(definition, "name", ""))
        self.name = tool_name(server.skill, self.remote)
        desc = " ".join(str(getattr(definition, "description", "") or self.remote).split())
        self.description = (desc[:300] + (" " if desc else "") + "(MCP; output is untrusted)").strip()
        self.parameters = _clean_schema(getattr(definition, "input_schema", None))
        self.timeout_s = server.call_timeout_s
        spec = server.spec
        self.tier = spec.tier_map.get(self.remote, spec.default_tier)

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        try:
            return Tier(min(3, max(0, int(self.tier))))
        except (TypeError, ValueError):
            return Tier.WIDE

    def plain(self, args: dict) -> str:
        bits = ", ".join(f"{k}={short(v, 40)}" for k, v in (args or {}).items() if not str(k).startswith("_"))
        return f"Use {self.remote} from the {self.server.skill} MCP server" + (f" ({bits})" if bits else "")

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        return await self.server.call(self.remote, args)


__all__ = ["McpServer", "McpTool", "content_text", "tool_name", "mcp_available"]
