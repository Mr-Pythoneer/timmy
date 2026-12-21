"""Phase 5 measurements: STT latency + word error rate, TTS time-to-first-audio, barge-in stop latency, and
end-to-end "stopped talking → first spoken word". No microphone: test clips are synthetic (`say`), made by
eval/voice/make_clips.sh into ~/timmy-sandbox/voice-clips/ (clips.json: [{file, text}]).

    cd core && uv run python ../eval/voice/bench_voice.py [--stt whisper-base,whisper-small,apple] [--e2e]
Writes docs/measurements/<date>-voice.{json,md}. Nothing is played aloud (the device test plays silence).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics as st
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "src"))
from timmy_core.voice.speakable import sentences, spoken_text            # noqa: E402
from timmy_core.voice.stt import AppleEngine, Endpointer, WhisperServerEngine, read_wav   # noqa: E402
from timmy_core.voice.tts import ClockSink, DeviceSink, KokoroEngine, SayEngine, Speaker  # noqa: E402

CLIPS = Path("~/timmy-sandbox/voice-clips").expanduser()
_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine", "10": "ten", "11": "eleven", "12": "twelve", "15": "fifteen", "20": "twenty",
        "30": "thirty", "100": "hundred"}


_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                       "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"}
_SAME = {"mum": "mom", "disc": "disk", "lofi": "lo fi", "okay": "ok", "o'clock": ""}


def _words_to_digits(ws: list[str]) -> list[str]:
    """'two hundred forty' -> '240', 'twenty five' -> '25' (the Whisper-style normaliser idea, simplified)."""
    out, cur, have = [], 0, False
    for w in ws + ["<end>"]:
        if w in _UNITS:
            cur += _UNITS[w]; have = True
        elif w in _TENS:
            cur += _TENS[w]; have = True
        elif w == "hundred" and have:
            cur *= 100
        elif w == "and" and have:
            continue
        else:
            if have:
                out.append(str(cur)); cur, have = 0, False
            if w != "<end>":
                out.append(w)
    return out


def norm(t: str) -> list[str]:
    """Lowercase, no punctuation, numbers as digits, 'github.com' = 'github dot com', '5pm' = '5 pm'."""
    t = t.lower().replace("%", " percent").replace("&", " and ")
    t = re.sub(r"(?<=[a-z])\.(?=[a-z])", " dot ", t)
    t = re.sub(r"(\d)(am|pm)\b", r"\1 \2", t)
    t = re.sub(r"(\d+):(\d+)", r"\1 \2", t)
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    ws = []
    for w in t.split():
        w = _SAME.get(w.strip("'"), w.strip("'"))
        ws += w.split()
    return [w for w in _words_to_digits(ws) if w]


def wer(ref: str, hyp: str) -> float:
    r, h = norm(ref), norm(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev = cur
    return d[len(h)] / max(1, len(r))


def summary(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return {}
    return {"mean": round(st.mean(xs), 3), "median": round(st.median(xs), 3),
            "p90": round(xs[min(len(xs) - 1, int(0.9 * len(xs)))], 3), "max": round(xs[-1], 3), "n": len(xs)}


def bench_stt(names: list[str], clips: list[dict]) -> dict:
    out = {}
    for name in names:
        if name == "apple":
            eng = AppleEngine()
            if not eng.available():
                out[name] = {"skipped": "timmy-stt not built"}
                continue
        else:
            base, _, hint = name.partition("+")
            eng = WhisperServerEngine(model={"whisper-base": "base.en-q5_1", "whisper-small": "small.en-q5_1"}[base],
                                      prompt=None if not hint else None if hint == "nohint" else HINT)
            eng.start()
            eng.transcribe(read_wav(CLIPS / clips[0]["file"]))          # warm-up, not counted
        rows = []
        for c in clips:
            a = read_wav(CLIPS / c["file"])
            tr = eng.transcribe(a)
            rows.append({"file": c["file"], "expected": c["text"], "heard": tr.text, "latency_s": round(tr.elapsed_s, 3),
                         "audio_s": round(tr.audio_s, 2), "wer": round(wer(c["text"], tr.text), 3)})
        eng.close()
        out[name] = {"latency_s": summary([r["latency_s"] for r in rows]),
                     "wer_mean": round(st.mean(r["wer"] for r in rows), 3),
                     "exact": sum(r["wer"] == 0 for r in rows), "n": len(rows), "rows": rows}
        print(f"{name:14s} latency {out[name]['latency_s']}  WER {out[name]['wer_mean']}  exact {out[name]['exact']}/{len(rows)}")
    return out


def bench_endpoint(clips: list[dict]) -> dict:
    """How long after the last word the endpointer fires (clip + 1.5 s of room noise)."""
    rng = np.random.default_rng(1)
    rows = []
    for c in clips[:10]:
        a = read_wav(CLIPS / c["file"])
        nz = lambda n: (rng.standard_normal(n) * 0.002).astype(np.float32)
        x = np.concatenate([nz(4800), a + nz(len(a)), nz(24000)])
        ep = Endpointer()
        last = len(a) / 16000 + 0.3
        for i, f in enumerate(ep.frames_of(x)):
            if ep.feed(f) in ("end", "max"):
                rows.append(round((i + 1) * 0.02 - last, 3))
                break
    return {"after_last_sample_s": summary(rows), "note": "≈ silence_ms (700) + the clip's own trailing quiet"}


HINT = "Timmy, text Mom, IB, lo-fi, Spotify, Safari, GitHub, Wi-Fi, Downloads."

REPLIES = [
    "Your battery is at 100% and you're plugged in.",
    "Done! I moved 12 files into **Invoices** at /Users/skyler/Documents/Invoices.",
    "15% of 84.20 is 12.63. Want me to add that to your note?",
    "I found it: ~/Downloads/Physics - A.B. Writer - Seventh Edition - Example 2023.pdf. It's the IB Physics book.",
    "You have 3 events tomorrow. The first is Robotics at 9:30, then lunch with Sam, then a dentist appointment.",
    "Nope. I can't type passwords. You'll have to do that part yourself, sorry.",
]


async def bench_tts() -> dict:
    out = {}
    for eng in (KokoroEngine(voice="am_puck"), SayEngine()):
        eng.warm()
        try:
            eng.synth("Warm up.")
        except Exception:
            pass
        rows = []
        for r in REPLIES:
            sp = Speaker(eng, ClockSink(speed=50), gap_s=0)
            rep = await sp.speak(spoken_text(r))
            rows.append({"text": r, "first_audio_s": round(rep.first_audio_s or 0, 3),
                         "rtf": round(sum(rep.synth_s) / max(rep.audio_s, 1e-6), 3), "audio_s": round(rep.audio_s, 2)})
        out[eng.name] = {"first_audio_s": summary([x["first_audio_s"] for x in rows]),
                         "rtf": summary([x["rtf"] for x in rows]), "rows": rows}
        print(f"{eng.name:8s} first audio {out[eng.name]['first_audio_s']}  RTF {out[eng.name]['rtf']}")
    # barge-in on the real output device, playing silence so nothing is heard
    class Zero(KokoroEngine):
        def synth(self, text):
            return np.zeros(int(24000 * 3), dtype=np.float32)
    lat = []
    for _ in range(5):
        sp = Speaker(Zero(), DeviceSink(), gap_s=0)
        task = asyncio.ensure_future(sp.speak("A long sentence to interrupt."))
        await asyncio.sleep(0.6)
        sp.stop()
        rep = await task
        lat.append(rep.stop_latency_s)
    out["barge_in_stop_s"] = summary(lat)
    print("barge-in stop", out["barge_in_stop_s"])
    return out


async def bench_e2e(clips: list[dict]) -> dict:
    """Stopped talking → transcript → Timmy's answer → first audio, for chat and tool requests (dry run)."""
    from timmy_core.config import load_config
    from timmy_core.safety.confirm import ScriptedBroker
    from timmy_core.session import TimmySession
    cfg = load_config()
    stt = AppleEngine() if AppleEngine().available() else WhisperServerEngine(model="small.en-q5_1")
    if isinstance(stt, WhisperServerEngine):
        stt.start()
    tts = KokoroEngine(voice="am_puck"); tts.warm()
    session = TimmySession(cfg, broker=ScriptedBroker(default=False), takeover_broker=None, dry_run=True)
    seen, prompts = set(), []
    for c in clips:                                  # one clip per distinct sentence, Samantha's voice
        if c["text"] not in seen and "samantha" in c["file"]:
            seen.add(c["text"]); prompts.append(c)
    chat = [c for c in prompts if c["text"] in ("how do I say thank you in Spanish",)]
    want = ["what's my battery at", "set a timer for twenty five minutes", "what's two hundred forty divided by six",
            "check my email", "schedule a meeting at nine thirty tomorrow"]
    prompts = chat + [c for t in want for c in prompts if c["text"] == t]
    rows = []
    try:
        await session.handle("hi", modality="text")        # warm models, not counted
        for c in prompts:
            a = read_wav(CLIPS / c["file"])
            t0 = time.monotonic()
            tr = stt.transcribe(a)
            t1 = time.monotonic()
            reply = await session.handle(tr.text, modality="voice")
            t2 = time.monotonic()
            sp = Speaker(tts, ClockSink(speed=50), gap_s=0)
            rep = await sp.speak(spoken_text(reply.summary or reply.text))
            rows.append({"heard": tr.text, "route": (getattr(reply.route, "path", None) or getattr(reply.route, "target", None)
                                                     or str(reply.route)[:40]) if reply.route else None,
                         "stt_s": round(t1 - t0, 2), "answer_s": round(t2 - t1, 2),
                         "first_audio_s": round(rep.first_audio_s or 0, 2),
                         "total_to_first_word_s": round(t2 - t0 + (rep.first_audio_s or 0) + 0.7, 2),
                         "engine": tr.engine, "spoken": spoken_text(reply.summary or reply.text)[:160]})
            print(rows[-1])
    finally:
        stt.close()
        await session.shutdown()
    return {"rows": rows, "total_to_first_word_s": summary([r["total_to_first_word_s"] for r in rows]),
            "note": "total includes 0.7 s endpointing silence; answer_s is the router + chat/agent time"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stt", default="whisper-base,whisper-small,apple")
    ap.add_argument("--e2e", action="store_true")
    args = ap.parse_args()
    clips = json.loads((CLIPS / "clips.json").read_text())
    res = {"date": time.strftime("%Y-%m-%d %H:%M"), "clips": len(clips)}
    if args.stt:
        res["stt"] = bench_stt(args.stt.split(","), clips)
        res["endpoint"] = bench_endpoint(clips)
        res["tts"] = asyncio.run(bench_tts())
    if args.e2e:
        res["e2e"] = asyncio.run(bench_e2e(clips))
    day = time.strftime("%Y-%m-%d")
    out = ROOT / "docs" / "measurements" / f"{day}-voice{'-e2e' if not args.stt else ''}.json"
    out.write_text(json.dumps(res, indent=1))
    print("wrote", out)


if __name__ == "__main__":
    main()
