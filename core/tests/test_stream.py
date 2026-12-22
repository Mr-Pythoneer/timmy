"""Phase 8 contract §1: streamed answers. The summary extractor, the turn builder, the loop, the backend, the session.
Fakes only."""
from __future__ import annotations

import asyncio
import json
import random

import httpx
import pytest

from test_agent_loop import FakeBackend, FakePolicy, FakeTool, ev, final, make, reply, tc, tool_msgs
from test_session import FakeAgent, make as make_session
from timmy_core.agent.loop import FinalAnswer
from timmy_core.agent.stream import ContentStream, SummaryStream, TurnStream
from timmy_core.models.llamacpp import BackendError, LlamaRouterBackend, StreamBroken
from timmy_core.session import MeteredBackend

# ------------------------------------------------------------------ the summary extractor


def pieces(s, n):
    return [s[i:i + n] for i in range(0, len(s), n)]


def run_summary(parts):
    x = SummaryStream()
    out = [x.feed(p) for p in parts]
    for o in out:
        o.encode("utf-8")           # never half a surrogate pair
    return "".join(out)


TEXTS = ["Your battery is at 80%.", 'She said "hi" \\ and\nleft\t{"summary": "no"}', "naïve 日本 🎉 e\u0301 👩‍🚀",
         "ends in a backslash \\", "/slashes/ and \u2028 \x01 control", "a"]


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("ascii_", [True, False])
def test_summary_survives_every_split(text, ascii_):
    raw = json.dumps({"summary": text, "verified": ["x"]}, ensure_ascii=ascii_)
    assert run_summary(list(raw)) == text
    for i in range(len(raw) + 1):
        assert run_summary([raw[:i], raw[i:]]) == text
    rnd = random.Random(1)
    for _ in range(50):
        cuts = sorted(rnd.randrange(len(raw)) for _ in range(5))
        assert run_summary([raw[a:b] for a, b in zip([0, *cuts], [*cuts, len(raw)])]) == text


def test_summary_is_found_wherever_it_is():
    decoys = {"needs_user": 'say "summary": "decoy"', "verified": ["summary", {"summary": "nested"}, 1.5, None, True],
              "summary ": "not this", "nested": {"summary": "nor this"}, "summary": "the answer", "not_verified": ["after"]}
    for raw in (json.dumps(decoys), json.dumps(decoys, indent=3), json.dumps(decoys, separators=(",", ":"))):
        for n in (1, 2, 3, 7, 1000):
            assert run_summary(pieces(raw, n)) == "the answer"


def test_summary_key_may_be_escaped_and_whitespace_is_ignored():
    assert run_summary(pieces(' {\n "s\\u0075mmary" \t:\n  "ok" } ', 1)) == "ok"


def test_summary_emits_as_it_goes_not_at_the_end():
    x = SummaryStream()
    assert x.feed('{"summary": "Hel') == "Hel"
    assert x.feed("lo\\") == "lo"
    assert x.feed("n\\uD83D") == "\n"       # the first half waits
    assert x.feed("\\uDE00!") == "😀!"
    assert not x.done and x.feed('", "verified": ["no"]}') == "" and x.done


@pytest.mark.parametrize("raw,shown", [
    ('{"summary": 5}', ""), ('{"summary": null, "verified": ["a"]}', ""), ('{"summary": ["a"]}', ""), ('{}', ""), ('["summary"]', ""),
    ('{"verified": ["a"]}', ""), ('{"summary": "  \\n hi  "}', "hi  "), ('{"summary": "   "}', ""),
    ('{"summary": "a\\ud83d b"}', "a b"), ('{"summary": "a\\ude00b"}', "ab"),            # lone halves are dropped
    ('{"summary": "a\\qb"}', "a"), ('{"summary": "a\\u12zzb"}', "a"),                     # broken escapes end it
    ('"summary"', ""), ("no json at all", ""), ('{"summary": "cut o', "cut o")])
def test_summary_odd_input(raw, shown):
    for n in (1, 4, 1000):
        assert run_summary(pieces(raw, n)) == shown


# ------------------------------------------------------------------ plain text


def run_content(parts):
    c = ContentStream()
    return "".join([c.feed(p) for p in parts] + [c.end()])


@pytest.mark.parametrize("text,shown", [
    ("It is 5 < 6 and a<b, <i>x</i>", "It is 5 < 6 and a<b, <i>x</i>"),
    ("\n\n  Hi there", "Hi there"), ("\n\n", ""), ("ends with <", "ends with <"), ("ends with <thi", "ends with <thi"),
    ("<think>secret</think>\n\nHi", "Hi"), ("<think>secret", ""), ("a <think>s</think> b<think>t</think>c", "a bc"),
    ("Sure.\n<tool_call>\n{}</tool_call> x", "Sure.\n"), ("<function=fs_read>", "")])
def test_content(text, shown):
    for n in (1, 2, 3, 5, 1000):
        assert run_content(pieces(text, n)) == shown


# ------------------------------------------------------------------ the message comes out whole


def deltas(r, n=3):
    """A non-streamed reply as llama.cpp would stream it: reasoning, content, then each call's name and arguments."""
    msg = r["choices"][0]["message"]
    chunk = lambda **d: {"choices": [{"index": 0, "delta": d}]}
    yield chunk(role="assistant", content=None)
    for key in ("reasoning_content", "content"):
        for p in pieces(msg.get(key) or "", n):
            yield chunk(**{key: p})
    for i, c in enumerate(msg.get("tool_calls") or []):
        fn = c["function"]
        yield chunk(tool_calls=[{"index": i, "id": c["id"], "type": "function", "function": {"name": fn["name"], "arguments": ""}}])
        for p in pieces(fn["arguments"], n):
            yield chunk(tool_calls=[{"index": i, "function": {"arguments": p}}])
    yield {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    yield {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 9},
           "timings": {"prompt_n": 10, "cache_n": 90, "predicted_n": 9, "prompt_ms": 1.0, "predicted_ms": 2.0}}


def test_the_rebuilt_message_equals_the_whole_one():
    r = reply(tc("fs_read", {"path": "/a"}, cid="1"), tc("final_answer", {"summary": "x"}, cid="2"), content="Let me look.",
              reasoning="hmm")
    t = TurnStream(lambda s: None, lambda w: None)
    for c in deltas(r):
        t.feed(c)
    assert t.message() == r["choices"][0]["message"]


def test_interleaved_calls_are_merged_by_index():
    t = TurnStream(lambda s: None, lambda w: None)
    for i, name, args in ((1, "b", '{"y"'), (0, "a", '{"x"'), (1, None, ":2}"), (0, None, ":1}")):
        t.feed({"choices": [{"delta": {"tool_calls": [{"index": i, "id": name, "function": {"name": name, "arguments": args}}]}}]})
    assert [(c["id"], c["function"]["arguments"]) for c in t.message()["tool_calls"]] == [("a", '{"x":1}'), ("b", '{"y":2}')]


# ------------------------------------------------------------------ the loop


class StreamBackend(FakeBackend):
    """The same scripts, streamed. chat() is only for the turns that never stream."""
    async def chat_stream(self, model, body):
        assert body["stream_options"] == {"include_usage": True}
        for c in deltas(await FakeBackend.chat(self, model, body)):
            await asyncio.sleep(0)
            yield c


def make_streaming(script, **kw):
    agent, be, events = make(script, **kw)
    agent.backend = StreamBackend(be.script, be.on_call)
    return agent, agent.backend, events


def shown(events):
    """What a UI has on screen at the end."""
    text = ""
    for e in events:
        text = text + e.data["text"] if e.kind == "answer_token" else "" if e.kind == "answer_reset" else text
    return text


async def test_the_summary_streams_and_nothing_else_does():
    script = [reply(tc("fs_read", {"path": "SECRET-ARG", "summary": "not the answer"})),
              reply(tc("final_answer", {"verified": ["V"], "summary": 'All "good" 🎉', "not_verified": ["N"], "needs_user": "U"}))]
    agent, be, events = make_streaming(script)
    fa = await agent.run("read /tmp/ws/a")
    toks = ev(events, "answer_token")
    assert "".join(e.data["text"] for e in toks) == fa.summary == 'All "good" 🎉' and len(toks) > 3
    assert not ev(events, "answer_reset") and events[-1].kind == "final"


async def test_same_run_streamed_or_not():
    """Messages sent to the model, audit records and the other events don't depend on streaming."""
    def script():
        return [reply(tc("fs_read", {"path": "/a"}, cid="1"), content="Let me look.", reasoning="hm"),
                reply(tc("fs_read", cid="2", raw="{bad")), reply(tc("fs_write", {"path": "/b"}, cid="3")), final("done é")]
    runs = []
    for mk in (make, make_streaming):
        agent, be, events = mk(script(), session="s")
        fa = await agent.run("read /a")
        bodies = [{k: v for k, v in b.items() if k != "stream_options"} for b in be.bodies]
        runs.append((fa, bodies, agent.audit.records, [(e.kind, e.data) for e in events if not e.kind.startswith("answer_")]))
    for whole, streamed in zip(*runs):
        assert whole == streamed
    assert "answer_token" not in json.dumps(runs[1][2])


async def test_plain_text_answer_streams():
    agent, _, events = make_streaming([reply(content="<think>no</think>\n\nIt's 5 o'clock. ")])
    fa = await agent.run("time?")
    assert shown(events).strip() == fa.summary == "It's 5 o'clock." and not ev(events, "answer_reset")
    assert "no" not in "".join(e.data["text"] for e in ev(events, "answer_token"))


async def test_text_before_a_call_is_taken_back():
    agent, _, events = make_streaming([reply(tc("fs_read", {"path": "/a"}), content="Let me look."), final("read it")])
    fa = await agent.run("read /a")
    kinds = [e.kind for e in events]
    assert len(ev(events, "answer_reset")) == 1 and kinds.index("answer_reset") < kinds.index("tool_call")
    assert shown(events) == fa.summary == "read it"


async def test_blank_text_before_a_call_shows_nothing():
    agent, _, events = make_streaming([reply(tc("fs_read", {"path": "/a"}), content="\n\n"), final("ok")])
    await agent.run("read /a")
    assert not ev(events, "answer_reset") and shown(events) == "ok"


async def test_refused_final_answer_is_reset():
    bad = FakeTool("fs_write", ok=False, output="disk full")
    agent, be, events = make_streaming([reply(tc("fs_write", {"path": "/a"}), tc("final_answer", {"summary": "Saved it."})),
                                        final("It didn't save.")], tools=[bad])
    fa = await agent.run("write /a")
    assert len(ev(events, "answer_reset")) == 1 and shown(events) == fa.summary == "It didn't save."
    assert "Not finished" in tool_msgs(be.bodies[1])[-1]["content"]


async def test_run_stopped_after_a_streamed_summary():
    agent, _, events = make_streaming([reply(tc("fs_write", {"path": "/a"}), tc("fs_write", {"path": "/b"}),
                                             tc("final_answer", {"summary": "Both saved."}))],
                                      policy=FakePolicy({"fs_write": "ask"}))
    fa = await agent.run("write them")
    kinds = [e.kind for e in events]
    assert fa.stopped == "user_denied" and shown(events) == "" and kinds.index("answer_reset") < kinds.index("final")


async def test_unparsed_call_text_and_retry():
    agent, _, events = make_streaming([reply(content="OK. <tool_call>{broken"), final("done")])
    fa = await agent.run("x")
    assert fa.summary == shown(events) == "done" and len(ev(events, "answer_reset")) == 1
    assert "tool_call" not in "".join(e.data["text"] for e in ev(events, "answer_token"))


@pytest.mark.parametrize("raw", ['{"summary": "half an ans', '{"summary": "one", "summary": "two"}', '{"summary": "bad \\q esc"}'])
async def test_a_summary_that_ends_up_different_is_reset(raw):
    agent, _, events = make_streaming([reply(tc("final_answer", raw=raw))])
    fa = await agent.run("x")
    assert ev(events, "answer_token") and shown(events) in ("", fa.summary) and len(ev(events, "answer_reset")) == 1


async def test_two_final_answers_the_last_one_counts():
    agent, _, events = make_streaming([reply(tc("final_answer", {"summary": "one"}, cid="1"),
                                             tc("final_answer", {"summary": "two"}, cid="2"))])
    fa = await agent.run("x")
    assert fa.summary == shown(events) == "two"


async def test_non_streaming_backends_and_the_plan_send_no_tokens():
    agent, _, events = make([final("done")])
    await agent.run("x")
    assert not ev(events, "answer_token")
    agent, be, events = make_streaming([final("done")])
    be.streams = False
    await agent.run("x")
    assert not ev(events, "answer_token")
    agent, be, events = make_streaming([reply(content="1. Look\n2. Check"), final("done")], plan=True)
    await agent.run("x")
    assert ev(events, "plan") and shown(events) == "done" and "stream_options" not in be.bodies[0]


async def test_cancel_and_timeout_take_the_text_back():
    closed = []

    class Hang(StreamBackend):
        async def chat_stream(self, model, body):
            try:
                yield {"choices": [{"delta": {"content": "Half an"}}]}
                await asyncio.sleep(30)
            finally:
                closed.append(1)
    agent, _, events = make([])
    agent.backend = Hang([])
    task = asyncio.create_task(agent.run("x"))
    await asyncio.sleep(0.05)
    assert shown(events) == "Half an"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [1] and events[-1].kind == "answer_reset"
    agent, _, events = make([], time_budget_s=0.1)
    agent.backend = Hang([])
    fa = await agent.run("x")
    assert fa.stopped == "time_budget" and closed == [1, 1] and shown(events) == ""


async def test_a_broken_stream_is_asked_again_whole():
    class Breaks(StreamBackend):
        async def chat_stream(self, model, body):
            yield {"choices": [{"delta": {"content": "Half"}}]}
            raise StreamBroken("stream: parse error")
    agent, _, events = make([])
    agent.backend = be = Breaks([final("done")])
    fa = await agent.run("x")
    assert fa.summary == "done" and fa.stopped is None and shown(events) == "" and "stream_options" not in be.bodies[0]


# ------------------------------------------------------------------ llama.cpp's stream


def llama(handler):
    be = LlamaRouterBackend.__new__(LlamaRouterBackend)
    be._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return be


def sse(*chunks, done=True):
    return httpx.Response(200, text="".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else ""))


async def drain(be):
    return [c async for c in be.chat_stream("m", {"messages": []})]


async def test_llama_stream_counts_gpu_work_and_retries_a_500():
    answers = [httpx.Response(500, text="proxy"), sse(*deltas(final("ok")))]
    be = llama(lambda req: answers.pop(0))
    assert len(await drain(be)) > 3 and not answers
    assert be.gpu_stats()["m"] == {"calls": 1, "prompt_computed": 10, "prompt_cached": 90, "generated": 9, "ms": 3.0}


async def test_llama_stream_errors():
    with pytest.raises(BackendError, match="400"):
        await drain(llama(lambda req: httpx.Response(400, text="bad")))
    with pytest.raises(StreamBroken, match="parse"):
        await drain(llama(lambda req: sse({"error": {"code": 500, "message": "failed to parse"}}, done=False)))
    with pytest.raises(StreamBroken, match="early"):
        await drain(llama(lambda req: sse({"choices": [{"delta": {"content": "x"}}]}, done=False)))


# ------------------------------------------------------------------ the session


async def test_metering_is_the_same_streamed():
    agent, _, events = make([])
    agent.backend = be = MeteredBackend(StreamBackend([final("done")]))
    await agent.run("x")
    c = be.calls[0]
    assert c["stream"] and c["kind"] == "tools" and shown(events) == "done"
    assert (c["prompt_tokens"], c["completion_tokens"], c["cached_tokens"], c["predicted_ms"]) == (100, 9, 90, 2.0)


async def test_escalation_takes_the_first_answer_back(tmp_path):
    class Streams(FakeAgent):
        async def run(self, request):
            fa = await FakeAgent.run(self, request)
            self.kw["on_event"](type("E", (), {"kind": "answer_token", "data": {"text": fa.summary}})())
            return fa
    s, events, _ = make_session(tmp_path, big="qwen-big")
    s.agent_factory = Streams
    FakeAgent.next_result = [FinalAnswer("?", not_verified=["everything"]), FinalAnswer("fixed", verified=["checked"])]
    r = await s.handle("open notes")
    assert r.final.summary == shown(events) == "fixed" and len(ev(events, "answer_reset")) == 1
