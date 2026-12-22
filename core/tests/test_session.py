"""TimmySession (front door): routing, chat, hand-off, agent path, escalation, stop, metrics. Fakes only."""
from __future__ import annotations

import pytest
import asyncio

from timmy_core.agent.loop import FinalAnswer
from timmy_core.router import Router
from timmy_core.router.classifier import ClassifierResult
from timmy_core.session import MeteredBackend, TimmySession, cloud_escalate, summarize_calls


class Cfg:
    def __init__(self, enabled=True, big=None, silent=False):
        self.data = {"router": {"enabled": enabled, "rules_first": True, "classifier_role": "chat",
                                "escalation": {"enabled": False, "local_big_model": big, "cloud": {"enabled": False}}},
                     "persona": {"name": "Timmy", "style": "funny"}, "paths": {"workspace": "/tmp/ws"},
                     "modality": {"always_silent": silent}, "safety": {"confirm_timeout_sec": 5},
                     "skills": {"app_drawers": False}}   # never touch the real ~/.timmy/app-drawers in tests
        self.home = None

    def model(self, name):
        return {"sampling": {"nothink": {}}, "thinking": {"supported": False}}


class Mgr:
    def __init__(self):
        self.loaded = {}
        self.ensured = []
        self.shut = False

    async def ensure(self, role):
        name = {"chat": "chat-m", "tool": "tool-m"}.get(role, role)
        return await self.ensure_model(name, role)

    async def ensure_model(self, model, role):
        self.ensured.append((role, model))
        self.loaded[model] = True
        return model

    def use(self, model):
        class U:
            async def __aenter__(s):
                return model

            async def __aexit__(s, *a):
                return False
        return U()

    def used(self):
        return 1_000_000 * len(self.loaded)

    def status(self):
        return {"models": sorted(self.loaded)}

    async def shutdown(self):
        self.shut = True
        self.loaded.clear()


class Be:
    def __init__(self, chat_text="Hi! I'm Timmy."):
        self.chat_text = chat_text

    async def chat(self, model, body):
        return {"choices": [{"message": {"content": self.chat_text}}], "usage": {"prompt_tokens": 50, "completion_tokens": 5}}


class Clf:
    def __init__(self, route="chat"):
        self.route = route

    async def classify(self, text):
        return ClassifierResult(self.route, False, False, 0.95, 0.95, 1.0)


class Audit:
    def __init__(self):
        self.records = []

    def write(self, **kw):
        self.records.append(kw)


class FakeAgent:
    runs: list = []

    def __init__(self, cfg, backend, manager, **kw):
        self.backend, self.manager, self.kw = backend, manager, kw
        self.confirm_timeout_s = 20.0
        FakeAgent.runs.append(self)
        self.result = kw.pop("_result", None)

    async def run(self, request):
        self.request = request
        model = await self.manager.ensure("tool")
        await self.backend.chat(model, {"tools": [1], "messages": []})
        self.kw["on_event"](type("E", (), {"kind": "tool_call", "data": {"tool": "fs_list"}})())
        return FakeAgent.next_result.pop(0) if FakeAgent.next_result else FinalAnswer("did it", verified=["listed"], steps=1)

    next_result: list = []


def make(tmp_path, *, enabled=True, clf_route="chat", chat_text="Hi! I'm Timmy.", big=None, events=None, silent=False):
    FakeAgent.runs, FakeAgent.next_result = [], []
    cfg = Cfg(enabled, big, silent)
    mgr, audit = Mgr(), Audit()
    be = MeteredBackend(Be(chat_text))
    rt = Router(cfg, mgr, be, classifier=Clf(clf_route), audit=audit, log_path=tmp_path / "r.jsonl")
    ev = events if events is not None else []
    s = TimmySession(cfg, broker=object(), takeover_broker=object(), on_event=ev.append, workspace=tmp_path,
                     backend=be, manager=mgr, router=rt, audit=audit, policy=object(), agent_factory=FakeAgent,
                     use_bridge=False)
    s._tool_ctx = lambda bridge: None
    return s, ev, mgr


async def test_chat_route(tmp_path):
    s, ev, mgr = make(tmp_path)
    r = await s.handle("hey timmy")
    assert r.route.route == "chat" and r.final is None and r.text == "Hi! I'm Timmy." and not r.spoken
    kinds = [e.kind for e in ev]
    assert kinds[0] == "route" and "chat_token" not in kinds and kinds[-1] == "final"   # Be has no chat_stream
    assert FakeAgent.runs == [] and mgr.ensured == [("chat", "chat-m")]
    m = r.extra["metrics"]
    assert m["model_calls"] == 1 and m["prompt_tokens"] == 50 and m["models_used"] == ["chat-m"]
    assert s.history[-1]["content"] == "Hi! I'm Timmy."


async def test_voice_is_spoken_text_is_not(tmp_path):
    s, _, _ = make(tmp_path)
    assert (await s.handle("hey timmy", modality="voice")).spoken
    s, _, _ = make(tmp_path, silent=True)
    assert not (await s.handle("hey timmy", modality="voice")).spoken


async def test_tool_route_runs_the_agent_with_router_categories(tmp_path):
    s, ev, mgr = make(tmp_path)
    r = await s.handle("find my resume pdf")
    assert r.route.route == "tool" and r.final.summary == "did it" and r.text.startswith("did it")
    a = FakeAgent.runs[0]
    assert "files" in a.kw["categories"] and a.request == "find my resume pdf"
    assert any(e.kind == "tool_call" for e in ev)       # agent events are forwarded
    assert r.extra["metrics"]["models_used"] == ["tool-m"]


async def test_disabled_router_always_uses_the_agent(tmp_path):
    s, ev, _ = make(tmp_path, enabled=False)
    r = await s.handle("tell me a joke")
    assert r.route.route == "tool" and len(FakeAgent.runs) == 1


async def test_chat_handoff_reroutes_to_the_agent(tmp_path):
    s, ev, _ = make(tmp_path, chat_text="[[DO]]")
    r = await s.handle("i cant sleep any ideas")          # no confident rule; classifier says chat
    assert r.extra["handoff"] and r.route.route == "tool" and len(FakeAgent.runs) == 1
    routes = [e.data["route"] for e in ev if e.kind == "route"]
    assert routes == ["chat", "tool"]


async def test_image_is_attached_to_the_request(tmp_path):
    s, _, _ = make(tmp_path)
    await s.handle("what is this", image=tmp_path / "a.png")
    a = FakeAgent.runs[0]
    assert "[image attached:" in a.request and "ui" in a.kw["categories"]


async def test_allow_categories_caps_the_agent(tmp_path):
    s, _, _ = make(tmp_path)
    s.allow_categories = {"os", "files", "meta"}
    await s.handle("search the web for snail facts")
    assert "web" not in FakeAgent.runs[0].kw["categories"]


async def test_escalation_event_without_a_model(tmp_path):
    s, ev, _ = make(tmp_path)
    FakeAgent.next_result = [FinalAnswer("stuck", stopped="loop", not_verified=["stopped early: loop"])]
    r = await s.handle("open notes")
    esc = [e for e in ev if e.kind == "escalation"]
    assert len(esc) == 1 and esc[0].data["attempted"] is False and esc[0].data["cloud"] == "disabled"
    assert len(FakeAgent.runs) == 1 and r.extra["escalated"] is False


async def test_escalation_retries_once_on_the_big_model(tmp_path):
    s, ev, mgr = make(tmp_path, big="qwen-big")
    FakeAgent.next_result = [FinalAnswer("?", stopped=None, verified=[], not_verified=["everything"]),
                             FinalAnswer("fixed", verified=["checked"])]
    r = await s.handle("open notes")
    assert len(FakeAgent.runs) == 2 and r.final.summary == "fixed" and r.extra["escalated"] == "qwen-big"
    assert ("tool", "qwen-big") in mgr.ensured
    assert [e.data["to"] for e in ev if e.kind == "escalation"] == ["qwen-big"]


async def test_cloud_is_a_disabled_stub():
    import pytest
    with pytest.raises(RuntimeError, match="disabled"):
        await cloud_escalate("x")


async def test_stop_cancels_the_running_request(tmp_path):
    s, ev, _ = make(tmp_path)
    started = asyncio.Event()

    class SlowAgent(FakeAgent):
        async def run(self, request):
            started.set()
            await asyncio.sleep(30)

    s.agent_factory = SlowAgent
    task = asyncio.create_task(s.handle("open notes"))
    await started.wait()
    await s.stop()
    r = await asyncio.wait_for(task, 2)
    assert r.text == "Stopped." and r.extra.get("stopped")


async def test_status_and_shutdown(tmp_path):
    s, _, mgr = make(tmp_path)
    st = s.status()
    assert st["router"] == {"enabled": True, "last": None} and "models" in st
    await s.handle("hey timmy")
    st = s.status()
    assert st["router"]["last"]["route"] == "chat" and st["models"] == {"models": ["chat-m"]}
    await s.shutdown()
    assert mgr.shut


def test_summarize_calls():
    calls = [{"model": "a", "prompt_tokens": 10, "completion_tokens": 2, "loaded": ["a"], "budget_used": 5, "ms": 1},
             {"model": "b", "prompt_tokens": None, "completion_tokens": 3, "loaded": ["a", "b"], "budget_used": 9, "ms": 2}]
    s = summarize_calls(calls)
    assert s["prompt_tokens"] == 10 and s["completion_tokens"] == 5 and s["peak_budget_bytes"] == 9
    assert s["models_used"] == ["a", "b"] and s["models_loaded"] == ["a", "b"]


async def test_rule_routed_chat_gets_no_handoff_instruction(tmp_path):
    s, _, _ = make(tmp_path)
    seen = []
    inner = s.backend.inner

    async def chat(model, body):
        seen.append(body["messages"][0]["content"])
        return await Be.chat(inner, model, body)
    inner.chat = chat
    await s.handle("hey timmy")                 # confident greeting rule
    await s.handle("i cant sleep any ideas")    # classifier route
    assert "[[DO]]" not in seen[0] and "[[DO]]" in seen[1]


async def test_the_robot_is_a_guest_only_while_its_request_runs(tmp_path):
    """The policy hears that a stranger may be talking, for that request and no longer, also when it fails."""
    s, _, _ = make(tmp_path)
    s._policy = type("P", (), {"guest": None})()
    seen = []

    async def look(*_a, **_k):
        seen.append((s.policy.guest, s.via))
        if len(seen) == 4:
            raise RuntimeError("broke")
        return "ok"

    s._handle = look
    await s.handle("a", via="robot")
    await s.handle("b", via="phone")
    await s.handle("c")
    with pytest.raises(RuntimeError):
        await s.handle("d", via="robot")
    assert seen == [("the robot", "robot"), (None, "phone"), (None, None), ("the robot", "robot")]
    assert s.policy.guest is None and s.via is None
    with pytest.raises(ValueError):
        await s.handle("e", via="fax")


async def test_a_policy_that_cannot_be_told_stops_a_guest(tmp_path):
    s, _, _ = make(tmp_path)              # its policy is a bare object()
    with pytest.raises(AttributeError):
        await s.handle("hello", via="robot")


async def test_questions_wait_longer_when_you_are_not_at_the_mac(tmp_path):
    s, _, _ = make(tmp_path, clf_route="tool")
    s._policy = type("P", (), {"guest": None})()
    for via in (None, "phone", "robot"):
        await s.handle("list my downloads", via=via)
    assert [a.confirm_timeout_s for a in FakeAgent.runs] == [20.0, 120.0, 120.0]


def test_a_no_is_not_tried_again_by_a_bigger_model():
    said = FinalAnswer("I didn't do this", verified=[], not_verified=["not done: x"])
    assert TimmySession._needs_escalation(said)
    said.refused = True
    assert TimmySession._needs_escalation(said) is None
    assert TimmySession._needs_escalation(FinalAnswer("x", stopped="loop", refused=True)) is None
