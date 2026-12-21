"""Router: rules + classifier combination, disabled mode, logging, categories. Fakes only, no model."""
from __future__ import annotations

import json
import math

import pytest

from timmy_core.agent.prompt import pick_categories
from timmy_core.router import ALL_CATEGORIES, Router, categories_for, combine
from timmy_core.router.classifier import PROMPTS, Classifier, ClassifierResult, _route_prob, build_prompt, EXAMPLES_V2
from timmy_core.router.rules import RuleHit


class Cfg:
    def __init__(self, enabled=True, **router):
        self.data = {"router": {"enabled": enabled, "rules_first": True, "classifier_role": "chat", **router}}
        self.home = None

    def model(self, name):
        return {"thinking": {"supported": True, "kwarg": "enable_thinking"}, "sampling": {"nothink": {}}}


class FakeClassifier:
    def __init__(self, route="chat", conf=0.95, vision=False, browser=False, error=None):
        self.calls = []
        self.r = ClassifierResult(route, vision, browser, conf, conf, 3.0)
        self.error = error

    async def classify(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        return self.r


class FakeAudit:
    def __init__(self):
        self.records = []

    def write(self, **kw):
        self.records.append(kw)
        return kw


def router(tmp_path, enabled=True, clf=None, **kw):
    return Router(Cfg(enabled, **kw), None, None, classifier=clf or FakeClassifier(), audit=FakeAudit(),
                  log_path=tmp_path / "router.jsonl", session="s1")


async def test_confident_rule_skips_the_classifier(tmp_path):
    clf = FakeClassifier("chat")
    r = await router(tmp_path, clf=clf).route("open spotify")
    assert (r.route, r.source) == ("tool", "rules") and clf.calls == []
    assert "os" in r.categories and "meta" in r.categories


async def test_unclear_text_goes_to_the_classifier(tmp_path):
    clf = FakeClassifier("chat", 0.9)
    r = await router(tmp_path, clf=clf).route("i cant sleep any ideas")
    assert (r.route, r.source) == ("chat", "classifier") and clf.calls == ["i cant sleep any ideas"]
    assert r.categories == set()


async def test_low_confidence_goes_to_tool(tmp_path):
    r = await router(tmp_path, clf=FakeClassifier("chat", 0.55)).route("i cant sleep any ideas")
    assert r.route == "tool" and "0.55" in r.reason


async def test_min_confidence_comes_from_config(tmp_path):
    r = await router(tmp_path, clf=FakeClassifier("chat", 0.75), min_confidence=0.8).route("i cant sleep any ideas")
    assert r.route == "tool"


async def test_classifier_error_goes_to_tool(tmp_path):
    r = await router(tmp_path, clf=FakeClassifier(error=ValueError("bad json"))).route("i cant sleep any ideas")
    assert (r.route, r.source) == ("tool", "default") and "bad json" in r.reason


async def test_disabled_router_always_returns_tool_but_still_runs_rules(tmp_path):
    clf = FakeClassifier("chat")
    rt = router(tmp_path, enabled=False, clf=clf)
    r = await rt.route("tell me a joke")
    assert (r.route, r.source) == ("tool", "default") and "rules: chat" in r.reason and clf.calls == []
    r = await rt.route("whats the weather tomorrow")
    assert r.route == "tool" and r.needs_browser and "web" in r.categories


async def test_image_forces_tool_with_vision(tmp_path):
    r = await router(tmp_path, clf=FakeClassifier("chat")).route("hmm", has_image=True)
    assert r.route == "tool" and r.needs_vision and "ui" in r.categories


async def test_every_decision_is_logged_and_audited(tmp_path):
    rt = router(tmp_path)
    await rt.route("hey timmy")
    await rt.route("open notes")
    lines = [json.loads(line) for line in (tmp_path / "router.jsonl").read_text().splitlines()]
    assert [l["route"] for l in lines] == ["chat", "tool"]
    assert len(lines[0]["sha256"]) == 16 and lines[0]["text"] == "hey timmy"
    assert [a["kind"] for a in rt.audit.records] == ["route", "route"] and rt.audit.records[0]["session"] == "s1"
    long = "x" * 200
    await rt.route(long)
    assert len(json.loads((tmp_path / "router.jsonl").read_text().splitlines()[-1])["text"]) == 80


def test_combine_weak_tool_rule_beats_chat_classifier():
    hit = RuleHit("tool", 0.75, reason="device complaint")
    c = ClassifierResult("chat", False, False, 0.99, 0.99, 1.0)
    assert combine(hit, c)[0] == "tool"
    # a weak chat rule doesn't overrule a tool classifier answer
    assert combine(RuleHit("chat", 0.6), ClassifierResult("tool", False, True, 0.9, 0.9, 1.0))[:3] == ("tool", False, True)


def test_combine_without_anything_is_tool():
    assert combine(None, None)[0] == "tool"


@pytest.mark.parametrize("text,vis,brw,need", [
    ("who won the game last night", False, True, {"web"}),
    ("what does this popup mean", True, False, {"ui"}),
    ("find my resume pdf", False, False, {"files"}),
    ("is the train late", False, True, {"web"}),         # no category words: the flag decides
])
def test_categories_survive_the_loops_second_pick(text, vis, brw, need):
    cats = categories_for(text, needs_vision=vis, needs_browser=brw)
    assert "meta" in cats and cats <= ALL_CATEGORIES
    assert need <= pick_categories(text, cats)       # what the agent will actually offer


def test_categories_without_any_signal_leave_everything_to_the_loop():
    assert categories_for("do the thing") == set(ALL_CATEGORIES)


# ---------- classifier ----------

def test_prompts_are_small_and_not_copied_from_the_eval_set():
    import pathlib
    import yaml
    items = yaml.safe_load((pathlib.Path(__file__).parents[2] / "eval/router/prompts.yaml").read_text())
    texts = {it["text"].lower() for it in items}
    for ex in EXAMPLES_V2:
        assert ex[0].lower() not in texts
    from timmy_core.router.classifier import SHOTS, shot_messages
    for name, p in PROMPTS.items():
        assert (len(p) + len(json.dumps(shot_messages(SHOTS.get(name, []))))) / 3.5 < 600, name   # est. tokens


def test_turn_shots_go_between_system_and_user():
    c = Classifier(Cfg(), None, None, prompt="v5-checklist-turns6")
    msgs = c.body("m", "hi")["messages"]
    assert msgs[0]["role"] == "system" and msgs[-1] == {"role": "user", "content": "hi"}
    assert len(msgs) == 2 + 2 * 6 and json.loads(msgs[2]["content"])["route"] in ("chat", "tool")


def test_classifier_body_is_constrained_and_thinking_off():
    c = Classifier(Cfg(), None, None)
    b = c.body("lfm3-1.7b", "hi")
    assert b["response_format"]["type"] == "json_schema" and b["temperature"] == 0.0
    assert b["chat_template_kwargs"] == {"enable_thinking": False}
    assert b["messages"][0]["content"] == PROMPTS[c.prompt_name]


def _lp(tok, alts):
    return {"token": tok, "logprob": math.log(dict(alts).get(tok, 0.5)),
            "top_logprobs": [{"token": t, "logprob": math.log(p)} for t, p in alts]}


def test_route_prob_reads_the_route_token():
    content = [_lp('{"', [('{"', 0.9)]), _lp("r", [("r", 0.9)]), _lp("out", [("out", 0.9)]), _lp("e", [("e", 0.9)]),
               _lp('":', [('":', 0.9)]), _lp(' "', [(' "', 0.9)]),
               _lp("tool", [("open", 0.5), ("tool", 0.3), ("chat", 0.1)])]
    p = _route_prob({"logprobs": {"content": content}}, "tool")
    assert p == pytest.approx(0.75)
    assert _route_prob({}, "tool") is None


class _Mgr:
    async def ensure(self, role):
        return "m"

    def use(self, model):
        class U:
            async def __aenter__(s):
                return model

            async def __aexit__(s, *a):
                return False
        return U()


class _Be:
    def __init__(self, content):
        self.content = content

    async def chat(self, model, body):
        return {"choices": [{"message": {"content": self.content}}], "usage": {"prompt_tokens": 300}}


async def test_classifier_parses_and_falls_back_to_self_confidence():
    c = Classifier(Cfg(), _Mgr(), _Be('{"route":"tool","needs_vision":false,"needs_browser":true,"confidence":0.7}'))
    r = await c.classify("x")
    assert (r.route, r.needs_browser, r.confidence) == ("tool", True, 0.7)


async def test_classifier_rejects_garbage():
    c = Classifier(Cfg(), _Mgr(), _Be("sure! tool"))
    with pytest.raises(ValueError):
        await c.classify("x")


def test_build_prompt_lists_examples():
    p = build_prompt([("hi", "chat", False, False), ("look here", "tool", True, False)])
    assert "hi -> chat" in p and "look here -> tool, vision" in p
