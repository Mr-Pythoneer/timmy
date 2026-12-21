"""Phase 5 voice: modality rule, spoken-friendly text, sentence streaming, push-to-talk, speaker, endpointer."""
from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from timmy_core.voice.modality import should_speak
from timmy_core.voice.ptt import PushToTalk, S
from timmy_core.voice.speakable import SentenceStream, sentences, spoken_text
from timmy_core.voice.stt import Endpointer, RATE
from timmy_core.voice.tts import ClockSink, SilentEngine, Speaker


# ---------------- modality rule (spec §12) ----------------

@pytest.mark.parametrize("modality,cfg,muted,expect", [
    ("voice", {}, None, True),
    ("text", {}, None, False),
    ("text", {"modality": {"speak_only_when_spoken_to": False}}, None, False),   # text never speaks
    ("voice", {"modality": {"always_silent": True}}, None, False),
    ("voice", {"voice": {"muted": True}}, None, False),
    ("voice", {}, True, False),
    ("voice", {"voice": {"muted": True}}, False, True),       # an explicit unmute wins over the config
    ("other", {}, None, False),
])
def test_modality_rule(modality, cfg, muted, expect):
    assert should_speak(modality, cfg, muted=muted) is expect


def test_session_uses_the_rule():
    from types import SimpleNamespace
    from timmy_core.session import TimmySession
    s = TimmySession.__new__(TimmySession)
    s.cfg = SimpleNamespace(data={"modality": {"always_silent": False}})
    assert s._spoken("voice") and not s._spoken("text")
    s.cfg = SimpleNamespace(data={"modality": {"always_silent": True}})
    assert not s._spoken("voice")


# ---------------- spoken-friendly text ----------------

def test_spoken_text_drops_code_urls_paths_markdown():
    s = spoken_text("**Done!** I saved it to /Users/skyler/Downloads/report-final.pdf.\n\n"
                    "```bash\nrm -rf build\n```\nSee https://www.example.com/a/b?c=1 for more 😊\n"
                    "- first thing\n- second thing")
    assert "```" not in s and "rm -rf" not in s and "http" not in s and "/Users" not in s and "😊" not in s
    assert "report-final.pdf" in s and "a link to example.com" in s and "**" not in s
    assert "first thing." in s and "second thing." in s


def test_spoken_text_caps_length_at_a_sentence():
    s = spoken_text("This is a sentence. " * 60)
    assert len(s) < 470 and s.endswith("The rest is on screen.")


def test_sentences_keep_decimals_and_abbreviations():
    assert sentences("15% of 84.20 is 12.63. Dr. Smith agrees! Next?") == \
        ["15% of 84.20 is 12.63.", "Dr. Smith agrees!", "Next?"]


def test_sentence_stream_releases_complete_sentences_only():
    st = SentenceStream()
    assert st.feed("Your battery is at 100") == []
    assert st.feed("%. You're plugged") == ["Your battery is at 100%."]
    assert st.feed(" in.") == []
    assert st.flush() == ["You're plugged in."]


# ---------------- push-to-talk ----------------

def kinds(actions):
    return [a.kind for a in actions]


def test_ptt_happy_path_voice():
    p = PushToTalk()
    assert kinds(p.handle("talk")) == ["open_mic"] and p.mic_open
    assert kinds(p.handle("vad_end")) == ["close_mic", "transcribe"] and not p.mic_open
    acts = p.handle("transcript", text="what's my battery at")
    assert kinds(acts) == ["show", "handle"] and acts[1].data == {"text": "what's my battery at", "modality": "voice"}
    assert kinds(p.handle("reply", text="100%.", speak=True)) == ["show", "speak"] and p.state == S.SPEAKING
    assert not p.mic_open                       # never listening while speaking
    p.handle("speech_done")
    assert p.state == S.IDLE


def test_ptt_press_again_stops_listening_and_esc_discards():
    p = PushToTalk()
    p.handle("talk")
    assert kinds(p.handle("talk")) == ["close_mic", "transcribe"]
    p = PushToTalk()
    p.handle("talk")
    assert kinds(p.handle("esc")) == ["close_mic", "discard_audio"] and p.state == S.IDLE


def test_ptt_barge_in_with_hotkey_or_esc():
    for ev in ("talk", "esc"):
        p = PushToTalk()
        p.handle("talk"); p.handle("vad_end"); p.handle("transcript", text="hi"); p.handle("reply", text="x", speak=True)
        assert kinds(p.handle(ev)) == ["stop_speech"] and p.state == S.IDLE and not p.mic_open


def test_ptt_text_never_speaks_and_busy_is_ignored():
    p = PushToTalk()
    acts = p.handle("text_submit", text="hello")
    assert acts[0].data["modality"] == "text"
    assert kinds(p.handle("talk")) == ["ignored"]                  # one request at a time
    assert kinds(p.handle("reply", text="hi", speak=False)) == ["show"] and p.state == S.IDLE


def test_ptt_empty_transcript_and_stop_everywhere():
    p = PushToTalk()
    p.handle("talk"); p.handle("max_length")
    assert p.handle("transcript", text="  ")[0].data["text"] == "I didn't catch that." and p.state == S.IDLE
    for setup in ([], ["talk"], ["talk", "vad_end"], ["talk", "vad_end", ("transcript", "x")]):
        p = PushToTalk()
        for e in setup:
            p.handle(*e[:1], **({"text": e[1]} if isinstance(e, tuple) else {})) if isinstance(e, tuple) else p.handle(e)
        acts = kinds(p.handle("stop"))
        assert p.state == S.IDLE and "show" in acts
        if p.history[-2:-1] and p.history[-2][2] == "thinking":
            assert "cancel_agent" in acts
    p = PushToTalk(); p.handle("talk"); p.handle("vad_end"); p.handle("transcript", text="x")
    assert "cancel_agent" in kinds(p.handle("stop"))
    assert kinds(p.handle("reply", text="late", speak=True)) == ["ignored"]   # a reply after Stop is dropped


# ---------------- speaker ----------------

def test_speaker_speaks_all_sentences_in_order():
    said = []
    sp = Speaker(SilentEngine(), ClockSink(speed=50), gap_s=0, on_event=lambda k, d: said.append(d.get("text")) if k == "sentence" else None)
    rep = asyncio.run(sp.speak("One. Two two. Three three three."))
    assert said == ["One.", "Two two.", "Three three three."] and rep.sentences == 3 and not rep.stopped


def test_speaker_barge_in_stops_within_a_block():
    sp = Speaker(SilentEngine(), ClockSink(speed=1.0), gap_s=0)

    async def go():
        task = asyncio.ensure_future(sp.speak("This is a fairly long sentence that would take a few seconds. And another one."))
        await asyncio.sleep(0.3)
        sp.stop()
        return await task
    rep = asyncio.run(go())
    assert rep.stopped and rep.stop_latency_s is not None and rep.stop_latency_s < 0.1 and rep.sentences == 1


def test_speaker_starts_before_the_reply_is_finished():
    """Streaming: the first sentence plays while the second hasn't even been generated."""
    sp = Speaker(SilentEngine(), ClockSink(speed=20), gap_s=0)
    times = {}

    async def slow_reply():
        yield "First sentence."
        await asyncio.sleep(0.5)                    # the model is still generating
        times["second_ready"] = time.monotonic()
        yield "Second sentence."

    async def go():
        t0 = time.monotonic()
        rep = await sp.speak_sentences(slow_reply())
        return rep, t0
    rep, t0 = asyncio.run(go())
    assert rep.sentences == 2 and rep.first_audio_s < 0.2       # didn't wait 0.5 s for sentence two


# ---------------- endpointer ----------------

def synth_utterance(speech_s=1.2, lead_s=0.4, tail_s=1.2, seed=0):
    rng = np.random.default_rng(seed)
    noise = lambda n: (rng.standard_normal(n) * 0.002).astype(np.float32)
    t = np.arange(int(speech_s * RATE)) / RATE
    speech = (0.2 * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t))).astype(np.float32)
    return np.concatenate([noise(int(lead_s * RATE)), speech + noise(len(speech)), noise(int(tail_s * RATE))])


def test_endpointer_finds_start_and_end_with_pre_roll():
    ep = Endpointer(silence_ms=700)
    events = []
    for i, f in enumerate(ep.frames_of(synth_utterance())):
        e = ep.feed(f)
        if e:
            events.append((e, i * 20))
        if e == "end":
            break
    assert [e for e, _ in events] == ["speech", "end"]
    start_ms, end_ms = events[0][1], events[1][1]
    assert 400 <= start_ms <= 700 and 1600 + 650 <= end_ms <= 1600 + 900
    a = ep.audio()
    assert 1.4 <= len(a) / RATE <= 2.0                # speech + pre-roll + ~200 ms tail, not the whole tail


def test_endpointer_caps_length_and_ignores_silence():
    ep = Endpointer(max_s=1.0)
    out = [ep.feed(f) for f in ep.frames_of(np.zeros(int(1.5 * RATE), dtype=np.float32))]
    assert "speech" not in out and "max" in out


def test_long_first_sentence_is_split_for_a_faster_start():
    from timmy_core.voice.speakable import speech_chunks
    parts = speech_chunks('I found it: "Physics - A.B. Writer - Seventh Edition - Example 2023.pdf". It is the IB book.')
    assert parts[0] == "I found it:" or len(parts[0]) < 40
    assert speech_chunks("Short one. Next.") == ["Short one.", "Next."]


def test_apple_times_become_clock_times():
    from timmy_core.voice.stt import fix_times
    assert fix_times("schedule a meeting at 930 tomorrow") == "schedule a meeting at 9:30 tomorrow"
    assert fix_times("wake me at 7.15") == "wake me at 7:15"
    assert fix_times("I have 930 points") == "I have 930 points"
    assert fix_times("at 2015 we moved") == "at 20:15 we moved"     # ambiguous, read as a time
    assert fix_times("at 999") == "at 999"


def test_engines_follow_the_roles_config(monkeypatch):
    from timmy_core.voice import stt as S, tts as T
    monkeypatch.setattr(S.AppleEngine, "available", lambda self: False)
    e = S.make_stt({"roles": {"stt": {"engine": "apple", "whisper_model": "base.en-q5_1"}}})
    assert isinstance(e, S.WhisperServerEngine) and e.model == "base.en-q5_1"      # apple missing -> whisper
    monkeypatch.setattr(S.AppleEngine, "available", lambda self: True)
    assert isinstance(S.make_stt({"roles": {"stt": {"engine": "apple"}}}), S.AppleEngine)
    assert isinstance(T.make_engine({"roles": {"tts": {"engine": "say"}}}), T.SayEngine)
    k = T.make_engine({"roles": {"tts": {"engine": "kokoro", "voice": "bm_fable"}}})
    assert getattr(k, "voice", None) in ("bm_fable", None)


def test_endpointer_reads_voice_config():
    from types import SimpleNamespace
    from timmy_core.voice.cli import endpointer_for
    ep = endpointer_for(SimpleNamespace(data={"voice": {"silence_ms": 500, "max_utterance_s": 10}}))
    assert ep.silence_frames == 25 and ep.max_frames == 500
