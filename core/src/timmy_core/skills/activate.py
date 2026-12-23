"""Skill activation: one SkillManager per agent run (or per session, if reused).

``activate(name)`` returns the skill's body wrapped in ``<skill_content>`` and makes
its tools callable:
- ``metadata.timmy.tools``: built-in tools, already in the registry; the loop swaps
  them into the offered list (``data["suggest_tools"]`` → ``Agent._offer_more``);
- ``python_tools``: Tool classes imported from ``tools.py`` (or another module) in
  the skill folder;
- ``mcp``: a stdio MCP server, started now; each of its tools becomes
  ``mcp__<skill>__<tool>``.

A skill tool may not take the name of a built-in tool or of another skill's tool.
``close()`` stops every MCP server (``Agent.run`` calls it when the run ends) and
forgets the active skills.
"""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from ..tools.base import Tool, ToolResult
from .catalog import CATALOG_TOKENS, Catalog, Skill, load_catalog, score
from .mcp_bridge import McpServer, McpTool

META_TOOLS = ("activate_skill", "find_tools")


@dataclass
class ActiveSkill:
    skill: Skill
    visible: list[str] = field(default_factory=list)        # every tool name this skill made visible
    own: dict[str, Tool] = field(default_factory=dict)      # python + MCP tools it brought
    server: McpServer | None = None


def _cfg_skills(cfg: Any) -> dict:
    return ((getattr(cfg, "data", None) or {}).get("skills") or {})


def skills_enabled(cfg: Any) -> bool:
    return bool(_cfg_skills(cfg).get("enabled", True))


def _load_python_tool(skill: Skill, dotted: str) -> type[Tool]:
    mod_name, _, cls_name = dotted.rpartition(".")
    rel = Path(*mod_name.split("."))
    file = (skill.path / rel).with_suffix(".py")
    if not file.is_file():
        file = skill.path / rel / "__init__.py"
    root = skill.path.resolve()
    try:
        file.resolve().relative_to(root)
    except ValueError:
        raise ImportError(f"{dotted} is outside the skill folder") from None
    if not file.is_file():
        raise ImportError(f"{rel}.py is not in the {skill.name} skill folder")
    key = f"timmy_skill_{skill.name.replace('-', '_')}_{mod_name.replace('.', '_')}"
    mod = sys.modules.get(key)
    if mod is None or getattr(mod, "__file__", None) != str(file):
        spec = importlib.util.spec_from_file_location(key, file)
        if spec is None or spec.loader is None:
            raise ImportError(f"can't load {file}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(key, None)
            raise
    cls = getattr(mod, cls_name, None)
    if not (isinstance(cls, type) and issubclass(cls, Tool)):
        raise ImportError(f"{dotted} is not a Tool class")
    return cls


class SkillManager:
    def __init__(self, catalog: Catalog, *, cfg: Any = None, idle_s: float | None = None,
                 log_dir: Path | None = None, catalog_tokens: int | None = None,
                 builtin_tools: Callable[[], dict[str, Any]] | None = None):
        sc = _cfg_skills(cfg)
        self.catalog = catalog
        self.cfg = cfg
        self.idle_s = float(idle_s if idle_s is not None else sc.get("mcp_idle_s", 120))
        self.catalog_tokens = int(catalog_tokens if catalog_tokens is not None else sc.get("catalog_tokens", CATALOG_TOKENS))
        if log_dir is None:
            try:
                log_dir = Path(cfg.home) / "logs"
            except Exception:
                log_dir = Path("~/.timmy/logs").expanduser()
        self.log_dir = Path(log_dir)
        self.active: dict[str, ActiveSkill] = {}
        self.workspace: Path | None = None     # where an app bridge may put new files; the agent fills it in
        self.on_event: Callable[[str, dict], None] | None = None
        self.offered: Callable[[], set[str]] = lambda: set()
        self._builtin_tools = builtin_tools
        self._meta: dict[str, Tool] | None = None
        self._py_names: dict[str, list[str]] = {}

    @classmethod
    def from_config(cls, cfg: Any, **kw: Any) -> "SkillManager":
        return cls(load_catalog(cfg), cfg=cfg, **kw)

    # ------------------------------------------------------------ registry views
    def builtin_tools(self) -> dict[str, Any]:
        if self._builtin_tools is not None:
            return self._builtin_tools()
        from ..tools import ALL_TOOLS
        return dict(ALL_TOOLS)

    def meta_tools(self) -> dict[str, Tool]:
        """activate_skill and find_tools, bound to this manager (their schema lists the skill names)."""
        if self._meta is None:
            from ..tools.skills import ActivateSkill, FindTools
            self._meta = {"activate_skill": ActivateSkill(self), "find_tools": FindTools(self)}
        return self._meta

    def tools(self) -> dict[str, Tool]:
        """Meta tools plus every tool an active skill brought (not the built-ins it made visible)."""
        out: dict[str, Tool] = dict(self.meta_tools())
        for a in self.active.values():
            out.update(a.own)
        return out

    def catalog_text(self) -> str:
        return self.catalog.catalog_text(self.catalog_tokens)

    def _emit(self, kind: str, **data: Any) -> None:
        if self.on_event:
            try:
                self.on_event(kind, data)
            except Exception:
                pass

    # ------------------------------------------------------------ activation
    async def activate(self, name: str) -> ToolResult:
        name = str(name or "").strip()
        skill = self.catalog.get(name) or self.catalog.get(name.lower().replace(" ", "-").replace("_", "-"))
        if skill is None:
            near = [s.name for _, s in self.catalog.search(name, k=3)]
            hint = f" Closest: {', '.join(near)}." if near else ""
            return ToolResult(ok=False, output=f"There is no skill called {name!r}.{hint} "
                                               f"Skills: {', '.join(self.catalog.listed_names())}, or app-<name> for an app.",
                              data={"error": "unknown_skill"})
        notes: list[str] = []
        act = self.active.get(skill.name)
        if act is None:
            act = ActiveSkill(skill)
            builtins = self.builtin_tools()
            taken = set(builtins) | set(self.tools())
            for t in skill.tools:
                if t in builtins:
                    act.visible.append(t)
                else:
                    notes.append(f"(built-in tool {t!r} doesn't exist here)")
            for dotted in skill.python_tools:
                try:
                    tool = _load_python_tool(skill, dotted)()
                except Exception as e:  # noqa: BLE001 - a broken skill must not break the run
                    notes.append(f"(couldn't load {dotted}: {type(e).__name__}: {e})")
                    continue
                if tool.name in taken:
                    notes.append(f"(tool {tool.name!r} skipped: that name is taken)")
                    continue
                act.own[tool.name] = tool
                act.visible.append(tool.name)
                taken.add(tool.name)
            if skill.mcp is not None:
                spec = skill.mcp
                if self.workspace is not None and skill.name.startswith("app-"):
                    spec = replace(spec, env={**spec.env, "TIMMY_WORKSPACE": str(self.workspace)})
                server = McpServer(skill.name, spec, skill.path, log_dir=self.log_dir, idle_s=self.idle_s)
                try:
                    defs = await server.list_tools()
                except Exception as e:  # noqa: BLE001
                    await server.stop()
                    notes.append(f"(its MCP server didn't start: {e})")
                    defs = []
                else:
                    act.server = server
                    self._emit("mcp_started", skill=skill.name, tools=[d.name for d in defs])
                for d in defs:
                    tool = McpTool(server, d)
                    if tool.name in taken:
                        notes.append(f"(MCP tool {tool.name!r} skipped: that name is taken)")
                        continue
                    act.own[tool.name] = tool
                    act.visible.append(tool.name)
                    taken.add(tool.name)
                if skill.name.startswith("app-"):    # the app's own tools first: the slots for tools can run out
                    act.visible.sort(key=lambda n: n not in act.own)
            if skill.mcp is not None and act.server is None and not act.own and not act.visible:
                return ToolResult(ok=False, output=f"The {skill.name} skill couldn't open. " + " ".join(notes),
                                  data={"error": "skill_failed"})
            self.active[skill.name] = act
            self._emit("skill_activated", skill=skill.name, tools=list(act.visible))
        tools_line = (f"Tools now available: {', '.join(act.visible)}." if act.visible
                      else "This skill has no tools of its own; follow its instructions with your current tools.")
        out = f'<skill_content name="{skill.name}">\n{skill.body}\n</skill_content>\n{tools_line}'
        if notes:
            out += "\n" + " ".join(notes)
        return ToolResult(ok=True, output=out, untrusted=not skill.builtin,
                          source=f"skill:{skill.name}" if not skill.builtin else None,
                          data={"suggest_tools": list(act.visible), "skill": skill.name})

    def owner_of(self, tool: str) -> str | None:
        """Which skill brings ``tool`` (for a helpful error, or auto-activation)."""
        if tool.startswith("mcp__"):
            rest = tool[5:]
            skill = rest.split("__", 1)[0]
            return skill if self.catalog.get(skill) else None
        for s in self.catalog.skills.values():
            if not s.listed:          # app drawers share generic UI tools; they never "own" one
                continue
            if tool in s.tools:
                return s.name
            if s.builtin and s.python_tools and tool in self._python_names(s):
                return s.name
        return None

    def _python_names(self, s: Skill) -> list[str]:
        if s.name not in self._py_names:
            names = []
            for dotted in s.python_tools:
                try:
                    names.append(_load_python_tool(s, dotted).name)
                except Exception:
                    pass
            self._py_names[s.name] = names
        return self._py_names[s.name]

    # ------------------------------------------------------------ search
    def search(self, query: str, k: int = 5) -> list[tuple[float, str, str, str]]:
        """Top ``k`` of the skills and the built-in tools: (score, kind, name, description)."""
        hits: list[tuple[float, str, str, str]] = []
        for sc, s in self.catalog.search(query, k=k * 2):
            hits.append((sc + 0.25, "skill", s.name, s.description))
        for name, t in self.builtin_tools().items():
            if name in META_TOOLS or name == "final_answer":
                continue
            sc = score(query, name, str(getattr(t, "description", "")))
            if sc > 0:
                hits.append((sc, "tool", name, str(getattr(t, "description", ""))))
        hits.sort(key=lambda h: (-h[0], h[1] != "skill", h[2]))
        return hits[:k]

    # ------------------------------------------------------------ shutdown
    async def close(self) -> None:
        for name, act in list(self.active.items()):
            if act.server is not None:
                try:
                    await act.server.stop()
                finally:
                    self._emit("mcp_stopped", skill=name)
        self.active.clear()


__all__ = ["SkillManager", "ActiveSkill", "META_TOOLS", "skills_enabled"]
