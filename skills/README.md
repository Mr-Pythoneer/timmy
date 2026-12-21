# Skills (drawers)

Each folder here is an [Agent Skill](https://agentskills.io/specification): a `SKILL.md` with YAML
frontmatter and a short Markdown body. Timmy shows one line per skill in its system prompt; the
model calls `activate_skill(name)` to read the body and get the skill's tools, or `find_tools(query)`
to search. Contract: `docs/phase4-contracts.md` §4.

Your own skills go in `~/.timmy/skills/<name>/SKILL.md`. Built-ins here win a name clash. Both
folders are protected: Timmy itself can't write to them, because a skill can run code.

```yaml
---
name: my-skill                 # a-z, 0-9, single hyphens; same as the folder
description: Short first sentence (the catalog line). Then when to use it, for find_tools.
license: MIT
metadata:
  timmy:
    tools: [run_shell]          # built-in tools shown while the skill is open
    python_tools: [tools.MyTool] # Tool subclasses in this folder's tools.py
    mcp:                         # a stdio MCP server, started on activation
      command: "{python}"        # {python} = Timmy's interpreter, {skill_dir} = this folder
      args: ["server.py"]
      env: {}
      tier_map: {read_thing: 0}  # per-tool tier 0-3; the policy can raise it, never lower it
      default_tier: 2
---
# My skill
How and when to use it, with one or two examples. Keep it under ~350 tokens.
```

MCP tools appear as `mcp__<skill>__<tool>`, every call goes through the safety policy, and their
output is treated as untrusted. Servers stop when the request ends (or after `skills.mcp_idle_s`).
Logs: `~/.timmy/logs/mcp-<skill>.log`.

Check a skill: `cd core && uv run python -c "from timmy_core.skills import parse_skill; print(parse_skill('../skills/math/SKILL.md', strict=True))"`
