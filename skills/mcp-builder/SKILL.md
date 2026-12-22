---
name: mcp-builder
description: "Build a new MCP server (new tools). Use for \"make a tool/MCP server for …\", \"connect Timmy to <service or program>\"."
license: MIT
---
# Make an MCP server

A user skill lives in `~/.timmy/skills/<name>/` (a protected folder: Timmy may not write there, by design, because skills can run code). Build it in the workspace first, test, then install.

1. In the workspace, make `<name>/server.py` (mcp 2.4 API, local stdio only, no network unless the user asked):
```
from mcp.server.mcpserver import MCPServer
mcp = MCPServer("<name>")

@mcp.tool()
def word_count(text: str) -> int:
    """Count words in text."""
    return len(text.split())

if __name__ == "__main__":
    mcp.run()
```
Docstrings become tool descriptions. Validate inputs; never touch secrets.

2. `<name>/SKILL.md`:
```
---
name: <name>
description: "What it does. Use for …"
metadata:
  timmy:
    mcp:
      command: "{python}"
      args: ["server.py"]
      tier_map: {word_count: 0}
      default_tier: 2
---
# <Name>
How and when to use each tool (mcp__<name>__<tool>).
```
Tiers: 0 pure computation, 1 reads, 2 changes things, 3 sends/posts/pays (always asks).

3. Test: run_shell `cd <name> && python3 -c "import server"`.
4. You can't install it yourself. Tell the user to move the folder to `~/.timmy/skills/<name>` in Finder. It shows up next run; activate_skill opens it.

Never copy someone else's server code without its license. Ask before any download (name, source, size).
