"""Skills and MCP drawers (docs/phase4-contracts.md §4).

- ``catalog``: find and parse ``SKILL.md`` files; the catalog lines for the prompt.
- ``activate``: ``SkillManager``, which opens skills and holds their tools.
- ``mcp_bridge``: MCP servers started by skills, wrapped as ``mcp__<skill>__<tool>``.

The meta tools ``activate_skill`` and ``find_tools`` live in ``tools/skills.py``.
"""
from .activate import META_TOOLS, ActiveSkill, SkillManager, skills_enabled
from .catalog import (CATALOG_TOKENS, Catalog, McpSpec, Skill, SkillError, builtin_dir, discover, load_catalog,
                      parse_skill, skill_dirs)
from .mcp_bridge import McpServer, McpTool

__all__ = ["SkillManager", "ActiveSkill", "META_TOOLS", "skills_enabled", "Catalog", "Skill", "McpSpec",
           "SkillError", "parse_skill", "discover", "load_catalog", "skill_dirs", "builtin_dir", "CATALOG_TOKENS",
           "McpServer", "McpTool"]
