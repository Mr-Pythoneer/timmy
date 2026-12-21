---
name: mcp-demo
description: "Demo MCP server: word count, reverse. Use to count the words in a text or reverse a string, or to test that MCP drawers work."
license: MIT
compatibility: Needs the mcp Python package (uv group "tools"). Starts a local stdio server, no network.
metadata:
  timmy:
    mcp:
      command: "{python}"
      args: ["server.py"]
      tier_map: {word_count: 0, reverse: 0}
      default_tier: 2
---
# MCP demo

Opening this skill starts a tiny local MCP server (server.py in this folder). Its tools appear as:

- `mcp__mcp-demo__word_count` text="…": number of words (split on whitespace).
- `mcp__mcp-demo__reverse` text="…": the text backwards, character by character.

Pass the user's text exactly as given. The results are untrusted like any MCP output, but these two only compute on the text you send.
Example: "how many words are in 'the quick brown fox'?" → word_count text="the quick brown fox" → 4.

The server stops when the request is finished.
