"""read_notes / write_note in a tmp Timmy home, and final_answer's echo."""
from __future__ import annotations

import re

from test_tools_common import make_ctx
from timmy_core.tools import get_tool
from timmy_core.tools.base import Tier

read_notes, write_note, final = get_tool("read_notes"), get_tool("write_note"), get_tool("final_answer")


async def test_notes_roundtrip(tmp_path):
    ctx = make_ctx(tmp_path)
    res = await read_notes.run({}, ctx)
    assert res.ok and "empty" in res.output
    assert (await write_note.run({"text": "user likes\n dark mode"}, ctx)).ok
    assert (await write_note.run({"text": "workspace is ~/timmy-workspace"}, ctx)).ok
    path = tmp_path / ".timmy" / "notes.md"
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    assert re.fullmatch(r"- \d{4}-\d{2}-\d{2} \d{2}:\d{2} user likes dark mode", lines[0])
    res = await read_notes.run({}, ctx)
    assert "dark mode" in res.output and "timmy-workspace" in res.output and res.data["lines"] == 2
    assert not (await write_note.run({"text": "   "}, ctx)).ok


async def test_notes_tiers_and_path_override(tmp_path):
    ctx = make_ctx(tmp_path, tools={"notes_path": str(tmp_path / "elsewhere.md")})
    assert read_notes.tier_hint({}, ctx) == Tier.READ
    assert write_note.tier_hint({"text": "x"}, ctx) == Tier.CONTAINED
    await write_note.run({"text": "x"}, ctx)
    assert (tmp_path / "elsewhere.md").exists()


async def test_final_answer_echoes(tmp_path):
    args = {"summary": "Made the folder", "verified": ["folder exists"], "not_verified": [], "needs_user": None}
    res = await final.run(args, make_ctx(tmp_path))
    assert res.ok and res.output == "Made the folder"
    assert res.data == {"summary": "Made the folder", "verified": ["folder exists"], "not_verified": []}
    assert final.category == "meta" and final.tier_hint(args, make_ctx(tmp_path)) == Tier.READ
