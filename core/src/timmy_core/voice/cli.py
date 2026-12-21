"""`timmy-core voice …`: the Phase 5 voice loop from a terminal (spec: "testable from a CLI first").

    timmy-core voice say "Hello, I'm Timmy." [--engine kokoro|say] [--voice am_puck]
    timmy-core voice transcribe clip.wav [--engine whisper|apple] [--model small.en-q5_1]
    timmy-core voice listen   [--engine …]        # mic → end of speech → text (Enter stops early)
    timmy-core voice ask      [--dry-run]         # Enter = talk / stop / interrupt; type a line = text request; q = quit

In a terminal the mic permission goes to the terminal app; in Phase 6 Timmy.app owns the mic and hotkeys and
drives the same PushToTalk machine over IPC. Audio is kept in memory only.
"""
from __future__ import annotations

import asyncio
import queue
import sys
import threading
import time
from typing import Any

import numpy as np

from .ptt import PushToTalk
from .speakable import spoken_text
from .stt import RATE, AppleEngine, Endpointer, WhisperServerEngine, make_stt, read_wav
from .tts import DeviceSink, KokoroEngine, SayEngine, Speaker, make_engine


def add_parser(sub) -> None:
    v = sub.add_parser("voice", help="speech in/out from the terminal (Phase 5)")
    vs = v.add_subparsers(dest="vcmd", required=True)
    s = vs.add_parser("say"); s.add_argument("text"); s.add_argument("--engine"); s.add_argument("--voice")
    t = vs.add_parser("transcribe"); t.add_argument("wav"); t.add_argument("--engine"); t.add_argument("--model")
    l = vs.add_parser("listen"); l.add_argument("--engine"); l.add_argument("--model")
    a = vs.add_parser("ask"); a.add_argument("--dry-run", action="store_true"); a.add_argument("--engine")


def _tts(cfg, engine: str | None, voice: str | None):
    if engine == "say":
        return SayEngine(voice=voice)
    if engine == "kokoro" or (engine is None and voice):
        return KokoroEngine(voice=voice or "am_puck")
    return make_engine(cfg)


def _stt(cfg, engine: str | None, model: str | None = None):
    if engine == "apple":
        return AppleEngine()
    if engine == "whisper" or model:
        return WhisperServerEngine(model=model or "small.en-q5_1")
    return make_stt(cfg)


class Mic:
    """16 kHz mono capture in 20 ms frames into a queue. Open only while listening."""

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.stream = None

    def open(self):
        import sounddevice as sd
        self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=RATE // 50,
                                     callback=lambda d, n, t, s: self.q.put(d[:, 0].copy()))
        self.stream.start()

    def close(self):
        if self.stream is not None:
            self.stream.stop(); self.stream.close(); self.stream = None
        while not self.q.empty():
            self.q.get_nowait()


def endpointer_for(cfg: Any = None) -> Endpointer:
    v = ((getattr(cfg, "data", None) or {}).get("voice") or {}) if cfg is not None else {}
    return Endpointer(silence_ms=int(v.get("silence_ms", 700)), max_s=float(v.get("max_utterance_s", 30)),
                      pre_roll_ms=int(v.get("pre_roll_ms", 300)))


def record_utterance(stop_flag: threading.Event, on_level=None, cfg: Any = None) -> tuple[np.ndarray, str]:
    mic, ep = Mic(), endpointer_for(cfg)
    mic.open()
    why = "stopped"
    try:
        while not stop_flag.is_set():
            try:
                f = mic.q.get(timeout=0.5)
            except queue.Empty:
                continue
            ev = ep.feed(f)
            if ev == "speech" and on_level:
                on_level("speaking…")
            if ev in ("end", "max"):
                why = "vad_end" if ev == "end" else "max_length"
                break
    finally:
        mic.close()
    return ep.audio(), why


async def run(cfg: Any, args) -> int:
    if args.vcmd == "say":
        sp = Speaker(_tts(cfg, args.engine, args.voice), DeviceSink())
        rep = await sp.speak(spoken_text(args.text))
        print(f"first audio after {rep.first_audio_s:.2f} s; {rep.audio_s:.1f} s of speech; synth {['%.2f' % x for x in rep.synth_s]}")
        return 0
    if args.vcmd == "transcribe":
        eng = _stt(cfg, args.engine, args.model)
        try:
            tr = eng.transcribe(read_wav(args.wav))
            print(f"{tr.text}\n({tr.engine}: {tr.elapsed_s:.2f} s for {tr.audio_s:.1f} s of audio)")
        finally:
            eng.close()
        return 0
    if args.vcmd == "listen":
        eng = _stt(cfg, args.engine, args.model)
        if isinstance(eng, WhisperServerEngine):
            eng.start()
        stop = threading.Event()
        threading.Thread(target=lambda: (sys.stdin.readline(), stop.set()), daemon=True).start()
        print("Listening… (stops when you pause; Enter stops now)", flush=True)
        audio, why = record_utterance(stop, on_level=lambda s: print(s, flush=True), cfg=cfg)
        t = time.monotonic()
        tr = eng.transcribe(audio)
        print(f"heard: {tr.text!r}  ({why}; transcript {time.monotonic() - t:.2f} s after you stopped)")
        eng.close()
        return 0
    if args.vcmd == "ask":
        return await _ask_loop(cfg, args)
    return 2


async def _ask_loop(cfg, args) -> int:
    from ..session import TimmySession
    from ..safety.confirm import TerminalBroker, TerminalTakeoverBroker
    ptt = PushToTalk()
    stt = _stt(cfg, args.engine)
    if isinstance(stt, WhisperServerEngine):
        stt.start()
    speaker = Speaker(make_engine(cfg), DeviceSink())
    session = TimmySession(cfg, broker=TerminalBroker(cfg), takeover_broker=TerminalTakeoverBroker(cfg),
                           dry_run=args.dry_run)
    lines: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    threading.Thread(target=lambda: [loop.call_soon_threadsafe(lines.put_nowait, l) for l in iter(sys.stdin.readline, "")],
                     daemon=True).start()
    print("Enter = talk (Enter again stops; Enter while I speak interrupts). Type text + Enter = typed request. q = quit.")
    speak_task = None
    stop_rec = threading.Event()
    rec_task = None
    try:
        while True:
            line = (await lines.get()).rstrip("\n")
            if line.strip().lower() == "q":
                break
            if line.strip():
                acts = ptt.handle("text_submit", text=line.strip())
            else:
                acts = ptt.handle("talk")
            for a in acts:
                if a.kind == "open_mic":
                    stop_rec.clear()
                    print("🎙 listening…", flush=True)
                    rec_task = loop.run_in_executor(None, record_utterance, stop_rec, None, cfg)
                    audio, why = await _await_rec_or_enter(rec_task, lines, stop_rec)
                    for b in ptt.handle(why if why in ("vad_end", "max_length") else "talk"):
                        if b.kind == "transcribe":
                            t = time.monotonic()
                            tr = await loop.run_in_executor(None, stt.transcribe, audio)
                            print(f"heard: {tr.text!r} ({time.monotonic() - t:.2f} s)")
                            for c in ptt.handle("transcript", text=tr.text):
                                if c.kind == "handle":
                                    speak_task = await _answer(session, ptt, speaker, c.data)
                                elif c.kind == "show":
                                    print(c.data.get("text") or "")
                elif a.kind == "handle":
                    speak_task = await _answer(session, ptt, speaker, a.data)
                elif a.kind == "stop_speech":
                    speaker.stop()
                    print("(interrupted)")
                elif a.kind == "ignored":
                    print(f"(busy: {a.data.get('why')})")
    finally:
        speaker.stop()
        if hasattr(session, "shutdown"):
            await session.shutdown()
        stt.close()
    return 0


async def _await_rec_or_enter(rec_task, lines, stop_rec):
    get = asyncio.ensure_future(lines.get())
    done, _ = await asyncio.wait({rec_task, get}, return_when=asyncio.FIRST_COMPLETED)
    if get in done:
        stop_rec.set()
    else:
        get.cancel()
    audio, why = await rec_task
    return audio, why


async def _answer(session, ptt, speaker, data):
    reply = await session.handle(data["text"], modality=data["modality"])
    print(f"\nTimmy: {reply.text}\n")
    acts = ptt.handle("reply", text=reply.text, speak=reply.spoken, spoken=spoken_text(reply.summary or reply.text))
    for a in acts:
        if a.kind == "speak":
            async def go():
                await speaker.speak(a.data["text"])
                ptt.handle("speech_done")
            return asyncio.ensure_future(go())
    return None
