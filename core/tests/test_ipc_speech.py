"""Phase 6 contract §3: voice replies are spoken after the reply; speech_start/speech_end; stop_speech;
muted; text never speaks; a new request silences the last answer."""
from __future__ import annotations

import asyncio
import json

import numpy as np

from ipc_fakes import make_server, sock_path  # noqa: F401  (fixtures)
from timmy_core.voice.tts import ClockSink, Engine, Speaker


class ToneEngine(Engine):
    sample_rate = 24000
    name = "tone"

    def __init__(self, seconds: float = 0.3):
        self.seconds = seconds

    def synth(self, text: str):
        return np.zeros(int(self.sample_rate * self.seconds), np.float32)


def factory(seconds=0.3, made=None):
    def make():
        sp = Speaker(ToneEngine(seconds), ClockSink(speed=1.0), gap_s=0)
        if made is not None:
            made.append(sp)
        return sp
    return make


async def _open(path):
    r, w = await asyncio.open_unix_connection(str(path))

    async def send(o):
        w.write(json.dumps(o).encode() + b"\n")
        await w.drain()

    async def recv(t=3.0):
        return json.loads(await asyncio.wait_for(r.readline(), t))
    return send, recv, w


async def _collect_until(recv, pred, t=5.0):
    out = []
    while True:
        m = await recv(t)
        out.append(m)
        if pred(m):
            return out


async def test_voice_reply_then_speech_events(make_server, sock_path):
    await make_server(speaker_factory=factory(0.2))
    send, recv, w = await _open(sock_path)
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "hi", "modality": "voice"}})
    msgs = await _collect_until(recv, lambda m: m.get("event") == "speech_end")
    kinds = [m.get("event") or ("reply" if m.get("id") == 1 else "?") for m in msgs]
    assert kinds.index("reply") < kinds.index("speech_start") < kinds.index("speech_end")
    start = next(m for m in msgs if m.get("event") == "speech_start")
    assert start["data"]["text"] == "echoed" and start["req"] == 1
    end = msgs[-1]["data"]
    assert end["stopped"] is False and end["req"] == 1
    w.close()


async def test_each_sentence_is_announced_when_it_plays(make_server, sock_path):
    made = []
    srv, _ = await make_server(speaker_factory=factory(0.2, made))
    send, recv, w = await _open(sock_path)
    srv._start_speech("One. Two two. Three.", 7, 3)
    t0, at, msgs = asyncio.get_running_loop().time(), [], []
    while not msgs or msgs[-1]["event"] != "speech_end":
        msgs.append(await recv())
        at.append(asyncio.get_running_loop().time() - t0)
    assert [m["event"] for m in msgs] == ["speech_start"] + ["speech_sentence"] * 3 + ["speech_end"]
    assert [m["data"] for m in msgs[1:-1]] == [{"text": t, "index": i, "audio_s": 0.2, "req": 7}
                                              for i, t in enumerate(["One.", "Two two.", "Three."])]
    assert all((m["req"], m["origin"]) == (7, 3) for m in msgs)
    assert at[2] - at[1] > 0.15 and at[3] - at[2] > 0.15          # as each one starts, not all up front
    assert made[0].on_event is None
    w.close()


async def test_an_answer_that_cuts_in_keeps_its_own_sentences(make_server, sock_path):
    """The real factory hands out one speaker, so the old speech's clean-up must not unhook the new one."""
    one = factory(0.15)()
    srv, _ = await make_server(speaker_factory=lambda: one)
    send, recv, w = await _open(sock_path)
    srv._start_speech("Old one. Old two. Old three.", 1, 3)
    await _collect_until(recv, lambda m: m.get("event") == "speech_sentence")
    srv._start_speech("New one. New two.", 2, 3)
    msgs = await _collect_until(recv, lambda m: m.get("event") == "speech_end" and m["data"]["req"] == 2)
    new = [m["data"]["text"] for m in msgs if m.get("event") == "speech_sentence" and m["data"]["req"] == 2]
    assert new == ["New one.", "New two."]
    w.close()


async def test_a_sentence_that_never_plays_is_not_announced(make_server, sock_path):
    srv, _ = await make_server(speaker_factory=factory(5.0))
    send, recv, w = await _open(sock_path)
    srv._start_speech("One. Two.", 7, 3)
    await _collect_until(recv, lambda m: m.get("event") == "speech_sentence")
    await send({"v": 1, "id": 1, "method": "stop_speech"})
    msgs = await _collect_until(recv, lambda m: m.get("event") == "speech_end")
    assert msgs[-1]["data"]["stopped"] is True and not [m for m in msgs if m.get("event") == "speech_sentence"]
    w.close()


async def test_text_and_muted_never_speak(make_server, sock_path):
    made = []
    await make_server(speaker_factory=factory(0.2, made))
    send, recv, w = await _open(sock_path)
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "hi", "modality": "text"}})
    await _collect_until(recv, lambda m: m.get("id") == 1)
    await send({"v": 1, "id": 2, "method": "handle", "params": {"text": "hi", "modality": "voice", "muted": True}})
    await _collect_until(recv, lambda m: m.get("id") == 2)
    try:
        m = await recv(0.4)
        assert m.get("event") not in ("speech_start", "speech_end"), m
    except asyncio.TimeoutError:
        pass
    assert made == []
    await send({"v": 1, "id": 3, "method": "handle", "params": {"text": "hi", "muted": "yes"}})
    bad = await _collect_until(recv, lambda m: m.get("id") == 3)
    assert bad[-1]["error"]["code"] == "bad_request"
    w.close()


async def test_stop_speech_is_barge_in(make_server, sock_path):
    await make_server(speaker_factory=factory(5.0))
    send, recv, w = await _open(sock_path)
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "hi", "modality": "voice"}})
    await _collect_until(recv, lambda m: m.get("event") == "speech_start")
    await send({"v": 1, "id": 2, "method": "status"})
    st = await _collect_until(recv, lambda m: m.get("id") == 2)
    assert st[-1]["result"]["speaking"] is True
    await asyncio.sleep(0.1)
    await send({"v": 1, "id": 3, "method": "stop_speech"})
    msgs = await _collect_until(recv, lambda m: m.get("id") == 3, t=2.0)
    assert msgs[-1]["result"]["stopped"] is True
    ends = [m for m in msgs if m.get("event") == "speech_end"]
    assert ends and ends[0]["data"]["stopped"] is True
    await send({"v": 1, "id": 4, "method": "stop_speech"})
    again = await _collect_until(recv, lambda m: m.get("id") == 4)
    assert again[-1]["result"]["stopped"] is False
    w.close()


async def test_new_request_and_stop_silence_speech(make_server, sock_path):
    made = []
    await make_server(speaker_factory=factory(5.0, made))
    send, recv, w = await _open(sock_path)
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "hi", "modality": "voice"}})
    await _collect_until(recv, lambda m: m.get("event") == "speech_start")
    await send({"v": 1, "id": 2, "method": "handle", "params": {"text": "again", "modality": "text"}})
    seen = {}

    def both(m):
        if m.get("event") == "speech_end":
            seen["end"] = m
        if m.get("id") == 2:
            seen["reply"] = m
        return len(seen) == 2
    await _collect_until(recv, both)
    assert seen["end"]["data"]["stopped"] is True and seen["end"]["data"]["req"] == 1
    await send({"v": 1, "id": 3, "method": "handle", "params": {"text": "hi", "modality": "voice"}})
    await _collect_until(recv, lambda m: m.get("event") == "speech_start")
    await send({"v": 1, "id": 4, "method": "stop"})
    msgs = await _collect_until(recv, lambda m: m.get("id") == 4)
    assert msgs[-1]["result"]["speech_stopped"] is True
    w.close()


async def test_no_speaker_factory_means_silent(make_server, sock_path):
    await make_server()
    send, recv, w = await _open(sock_path)
    await send({"v": 1, "id": 1, "method": "handle", "params": {"text": "hi", "modality": "voice"}})
    await _collect_until(recv, lambda m: m.get("id") == 1)
    try:
        m = await recv(0.3)
        assert m.get("event") not in ("speech_start",)
    except asyncio.TimeoutError:
        pass
    w.close()
