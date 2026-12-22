"""tell_claude: put a message into a new chat in the user's Claude app, ready to send.

Anthropic documents these links ("Open Claude Desktop with a link", support.claude.com, read 2026-12-22): they fill
in the message box and never send. So nothing leaves this Mac until the user presses Return.
"""
from __future__ import annotations

import re
from urllib.parse import quote

from ..defaults import CLAUDE_PLACES, Defaults
from .base import Tier, Tool, ToolContext, ToolResult, cfg_home, params, short
from .system import _run

LINKS = {"chat": "claude://claude.ai/new", "code": "claude://code/new", "cowork": "claude://cowork/new"}
PLACE = {"chat": "a new Claude chat", "code": "a new Claude Code session", "cowork": "a new Claude Cowork session"}
MAX_CHARS = 14_000        # Claude cuts longer text


class TellClaude(Tool):
    name = "tell_claude"
    description = ("Put a message for Claude into the user's Claude app, ready to send (the user presses Return). "
                   "text: the user's exact words, or what you found out for them.")
    parameters = params({"text": {"type": "string"},
                         "where": {"type": "string", "enum": list(CLAUDE_PLACES), "description": "only if the user named one"}},
                        ["text"])
    category = "os"
    timeout_s = 20
    priority = 7

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return f"Write to Claude, without sending it: “{short(args.get('text', ''), 200)}”"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        text = str(args["text"]).strip()
        if not text:
            return ToolResult(ok=False, output="There is no message.", data={"error": "bad_args"})
        if len(text) > MAX_CHARS:
            return ToolResult(ok=False, output=f"That is too long for Claude's link ({len(text)} characters, "
                                               f"at most {MAX_CHARS}). Shorten it.", data={"error": "too_long"})
        where = args.get("where") if args.get("where") in LINKS else Defaults.load(cfg_home(ctx.cfg)).claude
        fo = (ctx.extras or {}).get("focus")
        if fo is not None:
            fo.keep("Claude")               # the user has to press Return there, so it stays in front
        r = await _run(["/usr/bin/open", f"{LINKS[where]}?q={quote(text, safe='')}"], timeout_s=self.timeout_s)
        if r["exit_code"] != 0 or r["timed_out"]:
            return ToolResult(ok=False, output="The Claude app didn't open. Is it installed? (claude.ai/download)",
                              data={"error": "no_claude"})
        return ToolResult(ok=True, output=f"It's in {PLACE[where]}. Press Return there to send it.",
                          data={"where": where, "chars": len(text)})
