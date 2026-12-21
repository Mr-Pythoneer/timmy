"""The two meta tools the loop always offers when skills are on: activate_skill and find_tools.

The registry (``ALL_TOOLS``) holds unbound instances; they find the run's
``SkillManager`` in ``ctx.extras["skills"]``. The agent loop uses instances bound
to its own manager instead (``SkillManager.meta_tools()``), so the schema of
``activate_skill`` can list the skill names as an enum.
"""
from __future__ import annotations

from typing import Any

from .base import Tier, Tool, ToolContext, ToolResult, params, short


def _manager(bound: Any, ctx: ToolContext) -> Any:
    if bound is not None:
        return bound
    ex = getattr(ctx, "extras", None)
    return ex.get("skills") if isinstance(ex, dict) else None


class ActivateSkill(Tool):
    name = "activate_skill"
    description = "Open a skill: get its instructions and add its tools."
    category = "meta"
    priority = 30
    timeout_s = 40          # an MCP server may take a while to start
    output_cap = 6000
    parameters = params({"name": {"type": "string", "description": "skill name"}}, ["name"])

    def __init__(self, manager: Any = None):
        self.manager = manager
        if manager is not None:
            names = manager.catalog.names()
            listed = manager.catalog.listed_names() if hasattr(manager.catalog, "listed_names") else names
            if names and listed == names:
                self.parameters = params({"name": {"type": "string", "enum": names}}, ["name"])
            elif names:   # app drawers exist: an enum of 100+ names would bloat every prompt (and the server
                          # turns enums into a grammar, which would forbid app-<name>)
                self.parameters = params({"name": {"type": "string", "description":
                                          "a skill from the list, or app-<name> for an installed app"}}, ["name"])

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        try:
            m = _manager(self.manager, ctx)
            s = m.catalog.get(str((args or {}).get("name") or "")) if m is not None else None
            if s is not None and not s.builtin and s.runs_code:
                return Tier.CONTAINED     # a user skill that starts code (MCP server, python tools)
        except Exception:
            pass
        return Tier.READ

    def plain(self, args: dict) -> str:
        return f"Open the {short((args or {}).get('name') or '?', 40)} skill"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        m = _manager(self.manager, ctx)
        if m is None:
            return ToolResult(ok=False, output="Skills aren't available in this session.",
                              data={"error": "no_skills"})
        return await m.activate(args["name"])


class FindTools(Tool):
    name = "find_tools"
    description = "Search skills and hidden tools by keyword."
    category = "meta"
    priority = 31
    timeout_s = 10
    output_cap = 3000
    parameters = params({"query": {"type": "string"}}, ["query"])

    def __init__(self, manager: Any = None):
        self.manager = manager

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        return f"Search the skills for {short((args or {}).get('query') or '', 60)!r}"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        m = _manager(self.manager, ctx)
        if m is None:
            return ToolResult(ok=False, output="Skills aren't available in this session.",
                              data={"error": "no_skills"})
        q = str(args["query"])
        hits = m.search(q, k=5)
        if not hits:
            return ToolResult(ok=True, output=f"Nothing matches {q!r}. Skills: {', '.join(m.catalog.listed_names())}.",
                              data={"hits": []})
        try:
            offered = set(m.offered())
        except Exception:
            offered = set()
        lines, add = [], []
        for i, (_sc, kind, name, desc) in enumerate(hits, 1):
            d = short(" ".join(desc.split()), 110)
            if kind == "skill":
                state = " (active)" if name in m.active else ""
                lines.append(f"{i}. skill {name}{state}: {d} → activate_skill(name={name!r})")
            elif name in offered:
                lines.append(f"{i}. tool {name}: {d} (already available)")
            else:
                if len(add) < 2:
                    add.append(name)
                    lines.append(f"{i}. tool {name}: {d} (added: call it directly)")
                else:
                    lines.append(f"{i}. tool {name}: {d}")
        return ToolResult(ok=True, output="\n".join(lines),
                          data={"hits": [h[2] for h in hits], **({"suggest_tools": add} if add else {})})


__all__ = ["ActivateSkill", "FindTools"]
