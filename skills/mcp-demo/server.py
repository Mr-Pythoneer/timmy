"""A tiny stdio MCP server for the mcp-demo skill: word_count and reverse.

mcp 2.x renamed FastMCP to MCPServer (mcp.server.mcpserver). No network, no files.
Run by Timmy as: <python> server.py (cwd = this folder).
"""
from mcp.server.mcpserver import MCPServer

server = MCPServer("timmy-mcp-demo")


@server.tool()
def word_count(text: str) -> int:
    """Count the words in text (split on whitespace)."""
    return len(text.split())


@server.tool()
def reverse(text: str) -> str:
    """Return text reversed, character by character."""
    return text[::-1]


if __name__ == "__main__":
    server.run("stdio")
