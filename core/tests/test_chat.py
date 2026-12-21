"""Chat path: persona reply, [[DO]] hand-off, streaming hold-back. Fakes only."""
from __future__ import annotations

from timmy_core.chat import HANDOFF, chat_reply, claims_action, system_prompt, trim_words


class Cfg:
    def __init__(self, style="funny"):
        self.data = {"persona": {"name": "Timmy", "style": style}}

    def model(self, name):
        return {"sampling": {"nothink": {"temperature": 0.1}},
                "thinking": {"supported": True, "kwarg": "enable_thinking"}}


class Mgr:
    def __init__(self):
        self.roles = []

    async def ensure(self, role):
        self.roles.append(role)
        return "chat-model"

    def use(self, model):
        class U:
            async def __aenter__(s):
                return model

            async def __aexit__(s, *a):
                return False
        return U()


class Be:
    def __init__(self, text, chunks=None):
        self.text, self.chunks = text, chunks
        self.bodies = []

    async def chat(self, model, body):
        self.bodies.append(body)
        return {"choices": [{"message": {"content": self.text}}], "usage": {"prompt_tokens": 120, "completion_tokens": 9},
                "timings": {"prompt_n": 120, "predicted_n": 9, "prompt_ms": 50.0, "predicted_ms": 90.0}}

    async def chat_stream(self, model, body):
        self.bodies.append(body)
        for c in self.chunks:
            yield {"choices": [{"delta": {"content": c}}]}
        yield {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": len(self.chunks)}}


async def test_plain_reply_uses_chat_role_and_no_tools():
    mgr, be = Mgr(), Be("Hey! I'm here, mostly made of vibes.")
    r = await chat_reply(Cfg(), mgr, be, "hey timmy", [])
    assert not r.handoff and r.text.startswith("Hey!") and mgr.roles == ["chat"]
    body = be.bodies[0]
    assert "tools" not in body and body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["messages"][0]["content"] == system_prompt(Cfg()) and HANDOFF in body["messages"][0]["content"]
    assert r.usage["prompt_tokens"] == 120 and r.usage["completion_tokens"] == 9


async def test_handoff_marker():
    r = await chat_reply(Cfg(), Mgr(), Be("[[DO]]"), "open spotify", [])
    assert r.handoff and r.text == ""
    r = await chat_reply(Cfg(), Mgr(), Be("  [[DO]] "), "open spotify", [])
    assert r.handoff


async def test_claiming_an_action_is_a_handoff():
    r = await chat_reply(Cfg(), Mgr(), Be("Done! I've opened Spotify for you."), "spotify pls", [])
    assert r.handoff and "claimed" in r.reason
    for t in ("I've sent the email to Sam.", "Opening Notes now!", "I just muted your Mac."):
        assert claims_action(t), t
    for t in ("I've heard that one before.", "You can open Notes with Spotlight.", "Opening a jar is hard."):
        assert not claims_action(t), t


async def test_streaming_holds_back_the_marker():
    toks = []
    r = await chat_reply(Cfg(), Mgr(), Be("", chunks=["[[", "DO", "]]"]), "open x", [], on_token=toks.append)
    assert r.handoff and toks == []
    toks = []
    r = await chat_reply(Cfg(), Mgr(), Be("", chunks=["Ha", "! ", "Sure", "."]), "joke", [], on_token=toks.append)
    assert not r.handoff and "".join(toks) == "Ha! Sure." and r.text == "Ha! Sure."
    assert r.usage["completion_tokens"] == 4


async def test_history_is_capped():
    be = Be("ok")
    hist = [{"role": "user" if i % 2 == 0 else "assistant", "content": str(i)} for i in range(30)]
    await chat_reply(Cfg(), Mgr(), be, "now", hist, history_turns=2)
    msgs = be.bodies[0]["messages"]
    assert [m["content"] for m in msgs[1:]] == ["26", "27", "28", "29", "now"]


def test_trim_and_style():
    long = " ".join(["word"] * 50 + ["end."] + ["more"] * 100)
    out = trim_words(long, 120)
    assert len(out.split()) <= 120
    assert "No jokes" in system_prompt(Cfg("plain")) and "funny" in system_prompt(Cfg("funny"))


async def test_handoff_rule_can_be_left_out():
    be = Be("Sure, here's a tip.")
    r = await chat_reply(Cfg(), Mgr(), be, "tips?", [], allow_handoff=False)
    assert not r.handoff and HANDOFF not in be.bodies[0]["messages"][0]["content"]
    assert HANDOFF in system_prompt(Cfg(), True) and HANDOFF not in system_prompt(Cfg(), False)


def test_think_tag_leakage_is_removed():
    from timmy_core.chat import strip_think, trim_words
    assert strip_think("That's 40! Easy peasy.</think>240 divided by 6 is 40.") == "240 divided by 6 is 40."
    assert strip_think("<think>hmm</think>Hi there!") == "Hi there!"
    assert strip_think("Gracias!</think>") == "Gracias!"
    assert "think" not in trim_words("Sure.</think>Sure thing.")
