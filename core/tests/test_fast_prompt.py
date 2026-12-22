"""The model reads its long prompt once, not again for every small change (D-65)."""
from __future__ import annotations

import datetime as dt
import json
import struct

from test_agent_loop import FakeTool, final, make, reply, tc, tool_msgs
from test_manager import GB
from test_manager import make as make_manager
from test_skills import names_of, skill_agent

from timmy_core.agent.prompt import build_system_prompt, with_time
from timmy_core.models import template as t

QWEN = "{% for tool in tools %}\n" + t.TOOL + "{% endfor %}"


def gguf(text: str) -> bytes:
    raw = text.encode()
    return b"GGUF" + b"\0" * 20 + struct.pack("<Q", len(t.KEY)) + t.KEY + struct.pack("<IQ", 8, len(raw)) + raw + b"\0" * 50


def test_the_template_is_read_from_the_model_file(tmp_path):
    f = tmp_path / "m.gguf"
    f.write_bytes(gguf(QWEN))
    out = t.write_late_template("m", f, tmp_path / "templates")
    assert "late_tools is not defined" in out.read_text() and t.read_template(f) == QWEN


def test_an_unknown_template_is_left_alone(tmp_path):
    f = tmp_path / "m.gguf"
    for raw in (gguf("{{ tools | tojson }}"), b"not a model", gguf(QWEN)[:60]):
        f.write_bytes(raw)
        assert t.write_late_template("m", f, tmp_path / "templates") is None
    assert t.write_late_template("m", tmp_path / "missing.gguf", tmp_path) is None


async def test_a_skill_opened_mid_task_leaves_the_top_alone(tmp_path):
    script = [reply(tc("activate_skill", {"name": "math"}, cid="a1")), reply(tc("calc", {"expression": "2+3"}, cid="c1")), final("5")]
    agent, be, events, _ = skill_agent(script, tmp_path, tools=[FakeTool(f"t{i}", "files") for i in range(9)])
    be.late_tools = lambda model: True
    assert (await agent.run("What do these come to: 2 and 3?")).summary == "5"
    first, second = be.bodies[0], be.bodies[1]
    late = second["chat_template_kwargs"]["late_tools"]
    before = first["chat_template_kwargs"]["late_tools"]
    assert late == [*before, "calc"]                                                  # the list at the top is the same
    assert [n for n in names_of(second) if n not in late] == [n for n in names_of(first) if n not in before]
    assert second["messages"][:2] == first["messages"][:2]
    shown = tool_msgs(second)[0]["content"]
    assert json.loads(shown.split("<tools>\n")[1].split("\n</tools>")[0])["function"]["name"] == "calc"
    assert tool_msgs(be.bodies[2])[-1]["content"] == "2+3 = 5"


async def test_a_shortened_conversation_puts_late_tools_back_on_top(tmp_path):
    script = [reply(tc("activate_skill", {"name": "math"}, cid="a1")), reply(tc("t0", {}, cid="c1")), final("done")]
    agent, be, _, _ = skill_agent(script, tmp_path, tools=[FakeTool("t0", "files", output="x" * 60_000)])
    be.late_tools = lambda model: True
    agent._ctx_tokens = lambda: 4500
    await agent.run("What do these come to: 2 and 3?")
    last = be.bodies[-1]
    assert "late_tools" not in (last.get("chat_template_kwargs") or {}) and "calc" in names_of(last)
    assert "calc" in last["messages"][0]["content"].split("Tools this turn:")[1]


def test_the_clock_goes_with_the_request(tmp_path):
    p = build_system_prompt(workspace=tmp_path, tool_names=["fs_read"])
    assert str(dt.date.today().year) not in p
    assert with_time("Hi", dt.datetime(2026, 12, 22, 17, 2)) == "Hi\n\n(It is now Tuesday 2026-12-22 17:02.)"


async def test_the_request_carries_the_time():
    agent, be, _ = make([final("ok")])
    await agent.run("read it")
    assert be.bodies[0]["messages"][1]["content"].startswith("read it\n\n(It is now ")


async def test_early_loading_only_uses_free_memory(tmp_path):
    sizes = {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB}
    mgr, be, _ = make_manager(tmp_path, sizes)
    assert await mgr.warm("tool") and await mgr.warm("tool") and be.calls == [("load", "qwen3.5-4b")]
    mgr, be, _ = make_manager(tmp_path, sizes, available=5 * GB)          # 4 needed, 1.5 to spare: no
    assert not await mgr.warm("tool") and be.calls == []
    mgr, be, _ = make_manager(tmp_path, sizes, budget_gb=4.5)
    await mgr.ensure("chat")
    assert not await mgr.warm("tool") and be.calls == [("load", "qwen3.5-0.8b")]      # never at another's cost


async def test_the_top_is_the_same_for_every_request(tmp_path):
    tops = []
    for ask, tool in (("list the files", "files"), ("open the app", "os")):
        agent, be, _, _ = skill_agent([reply(tc("t0", {}, cid="c")), final("ok")], tmp_path, tools=[FakeTool("t0", tool), FakeTool("t1", tool)])
        be.late_tools = lambda model: True
        assert (await agent.run(ask)).summary == "ok"
        b = be.bodies[0]
        late = b["chat_template_kwargs"]["late_tools"]
        tops.append((b["messages"][0]["content"], [n for n in names_of(b) if n not in late]))
        user = b["messages"][1]["content"]
        assert late == ["t0", "t1"] and '"t0"' in user and user.split("The request:\n")[1].startswith(ask)
    assert tops[0] == tops[1] and tops[0][1] == ["activate_skill", "find_tools", "final_answer"]
    agent, be, _, _ = skill_agent([final("x")], tmp_path, tools=[FakeTool("t0", "files")])
    be.late_tools = lambda model: True
    assert await agent.prime()
    b = be.bodies[0]
    assert (b["messages"][0]["content"], names_of(b)) == tops[0] and b["max_tokens"] == 1


async def test_a_model_that_cant_take_tools_late_gets_the_old_prompt(tmp_path):
    agent, be, _, _ = skill_agent([final("x")], tmp_path, tools=[FakeTool("t0", "files")])
    assert not await agent.prime() and be.bodies == []
    await agent.run("list the files")
    assert "t0" in be.bodies[0]["messages"][0]["content"] and "<tools>" not in be.bodies[0]["messages"][1]["content"]
