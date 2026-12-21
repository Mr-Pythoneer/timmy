"""Meta tools: read_notes, write_note (Timmy's notebook) and final_answer."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path

from .base import Tier, Tool, ToolContext, ToolResult, cfg_home, params, short, tool_cfg


def notes_path(ctx: ToolContext) -> Path:
    """<cfg.home>/notes.md (~/.timmy/notes.md by default); tools.notes_path overrides."""
    p = tool_cfg(ctx.cfg).get("notes_path")
    if p:
        return Path(os.path.expandvars(str(p))).expanduser()
    return cfg_home(ctx.cfg) / "notes.md"


class ReadNotes(Tool):
    name = "read_notes"
    description = "Read Timmy's notebook (things noted in earlier sessions)."
    parameters = params({}, [])
    category = "meta"
    timeout_s = 10
    priority = 25

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        return "Read Timmy's notebook."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        p = notes_path(ctx)
        if not p.exists():
            return ToolResult(ok=True, output="(the notebook is empty)", data={"path": str(p), "lines": 0})
        text = await asyncio.to_thread(p.read_text, encoding="utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        # newest notes matter most: keep the tail when it's long
        if len(text) > self.output_cap:
            text = "[… older notes cut …]\n" + text[-(self.output_cap - 40):]
        return ToolResult(ok=True, output=text.strip() or "(the notebook is empty)",
                          data={"path": str(p), "lines": len(lines)})


class WriteNote(Tool):
    name = "write_note"
    description = "Add one dated line to Timmy's notebook, to remember something for later sessions."
    parameters = params({"text": {"type": "string"}}, ["text"])
    category = "meta"
    timeout_s = 10
    priority = 26

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return f"Note down: \"{short(args.get('text', ''), 80)}\"."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        text = " ".join(str(args["text"]).split())
        if not text:
            return ToolResult(ok=False, output="nothing to note", data={"error": "bad_args"})
        p = notes_path(ctx)
        line = f"- {datetime.now():%Y-%m-%d %H:%M} {text}\n"

        def append() -> None:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(line)

        await asyncio.to_thread(append)
        return ToolResult(ok=True, output=f"Noted: {text}", data={"path": str(p), "line": line.strip()})


class FinalAnswer(Tool):
    name = "final_answer"
    description = ("Finish: give the user a short summary, what you checked (verified), what you couldn't "
                   "check (not_verified), and needs_user if they must do something.")
    parameters = params({
        "summary": {"type": "string"},
        "verified": {"type": "array", "items": {"type": "string"}, "default": []},
        "not_verified": {"type": "array", "items": {"type": "string"}, "default": []},
        "needs_user": {"type": "string"},
    }, ["summary"])
    category = "meta"
    timeout_s = 5
    priority = 0

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        return f"Finish with: {short(args.get('summary', ''), 100)}"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        # the agent loop handles final_answer itself; running it only echoes the args back
        return ToolResult(ok=True, output=str(args.get("summary", "")), data=dict(args))


__all__ = ["ReadNotes", "WriteNote", "FinalAnswer", "notes_path"]
