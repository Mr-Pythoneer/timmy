"""Speech out (spec §9.2). Engines turn one sentence into audio; `Speaker` plays a queue of sentences, making
the next while the current one plays, and stops at once on barge-in.

- KokoroEngine: Kokoro-82M int8 via kokoro-onnx (D-07). Automatic pauses off: kokoro-onnx 0.6.1 crashes on
  very short text ("Done.") with them on, and we pace sentences ourselves.
- SayEngine: macOS `say` (the AVSpeechSynthesizer voices), the zero-download fallback.
- SilentEngine: tests.
Playback goes to the default output device, so it follows the system volume. Audio is never written to disk
except by `SayEngine`, which renders to a temp file and deletes it at once.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

KOKORO_DIR = Path("~/.timmy/models/tts/kokoro").expanduser()


class Engine:
    name = "engine"
    sample_rate = 24000

    def synth(self, text: str) -> np.ndarray:   # float32 mono in [-1, 1]
        raise NotImplementedError

    def warm(self) -> None:
        pass


class KokoroEngine(Engine):
    name = "kokoro"

    def __init__(self, voice: str = "am_puck", speed: float = 1.05, model: str = "int8",
                 model_dir: Path = KOKORO_DIR):
        self.voice, self.speed = voice, speed
        self.model_path = model_dir / f"kokoro-v1.0.{model}.onnx"
        self.voices_path = model_dir / "voices-v1.0.bin"
        self._k = None
        self._lock = threading.Lock()

    def _load(self):
        if self._k is None:
            from kokoro_onnx import Kokoro
            self._k = Kokoro(str(self.model_path), str(self.voices_path))
        return self._k

    def warm(self) -> None:
        with self._lock:
            self._load()

    def voices(self) -> list[str]:
        return list(self._load().get_voices())

    def synth(self, text: str) -> np.ndarray:
        with self._lock:
            k = self._load()
            audio, sr = k.create(text, voice=self.voice, speed=self.speed, lang="en-us",
                                 sentence_pause=0, clause_pause=0)
        self.sample_rate = sr
        return np.asarray(audio, dtype=np.float32)


class SayEngine(Engine):
    name = "say"
    sample_rate = 22050

    def __init__(self, voice: str | None = None, rate_wpm: int | None = None):
        self.voice, self.rate = voice, rate_wpm

    def synth(self, text: str) -> np.ndarray:
        import soundfile as sf
        fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="timmy-say-")
        os.close(fd)
        try:
            cmd = ["say", "-o", tmp, f"--data-format=LEI16@{self.sample_rate}"]
            if self.voice:
                cmd += ["-v", self.voice]
            if self.rate:
                cmd += ["-r", str(self.rate)]
            subprocess.run(cmd + ["--", text], check=True, capture_output=True, timeout=60)
            audio, sr = sf.read(tmp, dtype="float32")
            self.sample_rate = sr
            return audio if audio.ndim == 1 else audio.mean(axis=1)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass


class SilentEngine(Engine):
    """For tests: 'audio' whose length follows the text (60 ms per character), made instantly."""
    name = "silent"
    sample_rate = 16000

    def __init__(self, delay_s: float = 0.0):
        self.delay_s = delay_s

    def synth(self, text: str) -> np.ndarray:
        if self.delay_s:
            time.sleep(self.delay_s)
        return np.zeros(int(self.sample_rate * 0.06 * max(1, len(text))), dtype=np.float32)


def make_engine(cfg: Any = None) -> Engine:
    d = getattr(cfg, "data", cfg) or {}
    tts = ((d.get("roles") or {}).get("tts") or {}) if isinstance(d, dict) else {}
    eng = str(tts.get("engine", "kokoro"))
    if eng == "kokoro" and (KOKORO_DIR / "voices-v1.0.bin").exists():
        try:
            import kokoro_onnx  # noqa: F401
            return KokoroEngine(voice=str(tts.get("voice", "am_puck")), speed=float(tts.get("speed", 1.05)))
        except ImportError:
            pass
    return SayEngine(voice=tts.get("say_voice"))   # the AVSpeechSynthesizer voices ("avspeech" fallback)


# ---------------------------------------------------------------- playback

class Sink:
    """Where audio goes. `play` blocks until done or `stop()`; returns True if it finished."""

    def play(self, audio: np.ndarray, sr: int, stop: threading.Event) -> bool:
        raise NotImplementedError


class DeviceSink(Sink):
    """The default output device (follows the system volume), in 20 ms blocks so a stop lands within ~20 ms."""

    def __init__(self, block_ms: int = 20):
        self.block_ms = block_ms

    halted_at: float | None = None

    def play(self, audio, sr, stop) -> bool:
        """Callback-driven: the audio thread pulls 20 ms blocks and outputs silence from the first block after
        stop() (no waiting for a blocking write or for the device to close)."""
        import sounddevice as sd
        block = max(1, int(sr * self.block_ms / 1000))
        pos = [0]
        finished = threading.Event()
        self.halted_at = None

        def cb(outdata, frames, t, status):
            if stop.is_set():
                outdata.fill(0)
                if self.halted_at is None:
                    self.halted_at = time.monotonic()
                raise sd.CallbackStop
            chunk = audio[pos[0]:pos[0] + frames]
            outdata[:len(chunk), 0] = chunk
            if len(chunk) < frames:
                outdata[len(chunk):, 0] = 0
                raise sd.CallbackStop
            pos[0] += frames

        with sd.OutputStream(samplerate=sr, channels=1, dtype="float32", blocksize=block, latency="low",
                             callback=cb, finished_callback=finished.set):
            while not finished.wait(0.01):
                if stop.is_set() and self.halted_at is not None:
                    break
        return not stop.is_set()


class ClockSink(Sink):
    """Plays to nowhere but takes real time (or `speed`× faster): tests and benches without sound."""

    def __init__(self, speed: float = 1.0, block_ms: int = 20):
        self.speed, self.block_ms = speed, block_ms
        self.played_s = 0.0

    def play(self, audio, sr, stop) -> bool:
        dur = len(audio) / sr
        step = self.block_ms / 1000
        t = 0.0
        while t < dur:
            if stop.is_set():
                return False
            time.sleep(step / self.speed)
            t += step
            self.played_s += step
        return True


@dataclass
class SpeechReport:
    sentences: int = 0
    first_audio_s: float | None = None      # from speak() to the first sample out
    synth_s: list[float] = field(default_factory=list)
    audio_s: float = 0.0
    stopped: bool = False
    stop_latency_s: float | None = None     # from stop() to playback actually halted


class Speaker:
    """Speaks sentences in order. Synthesis of sentence n+1 overlaps playback of sentence n.

    speak(text) / feed(delta)+end(): queue text. stop(): barge-in, silences within one audio block and drops
    the queue. on_event(kind, data): speak_start, sentence (it plays now), speak_end,
    barge_in."""

    def __init__(self, engine: Engine, sink: Sink | None = None, *, gap_s: float = 0.12,
                 on_event: Callable[[str, dict], None] | None = None):
        self.engine, self.sink = engine, sink or DeviceSink()
        self.gap_s = gap_s
        self.on_event = on_event
        self._stop = threading.Event()
        self._stop_at: float | None = None
        self._halted_at: float | None = None
        self.speaking = False

    def _emit(self, kind: str, **data):
        if self.on_event:
            try:
                self.on_event(kind, data)
            except Exception:
                pass

    def stop(self) -> None:
        if self.speaking and not self._stop.is_set():
            self._stop_at = time.monotonic()
            self._stop.set()
            self._emit("barge_in")

    async def speak_sentences(self, parts) -> SpeechReport:
        """`parts`: an iterable or async iterable of sentences (already spoken-friendly)."""
        rep = SpeechReport()
        self._stop.clear()
        self._stop_at = self._halted_at = None
        self.speaking = True
        t0 = time.monotonic()
        self._emit("speak_start")
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        async def producer():
            try:
                if hasattr(parts, "__aiter__"):
                    async for p in parts:
                        await queue.put(p)
                else:
                    for p in parts:
                        await queue.put(p)
            finally:
                await queue.put(None)

        prod = asyncio.ensure_future(producer())

        def synth(text):
            ts = time.monotonic()
            fut = loop.run_in_executor(None, self.engine.synth, text)
            return text, ts, fut

        try:
            first = await queue.get()
            cur = synth(first) if first is not None else None
            while cur is not None and not self._stop.is_set():
                text, ts, fut = cur
                audio = await fut
                rep.synth_s.append(time.monotonic() - ts)
                if self._stop.is_set():
                    break
                if rep.first_audio_s is None:
                    rep.first_audio_s = time.monotonic() - t0
                self._emit("sentence", text=text, index=rep.sentences,
                           audio_s=round(len(audio) / self.engine.sample_rate, 3))
                rep.sentences += 1
                rep.audio_s += len(audio) / self.engine.sample_rate
                play = loop.run_in_executor(None, self.sink.play, audio, self.engine.sample_rate, self._stop)
                get = asyncio.ensure_future(queue.get())
                nxt = None
                # while this sentence plays, take the next one as soon as it exists and start making it
                done_set, _ = await asyncio.wait({play, get}, return_when=asyncio.FIRST_COMPLETED)
                if get in done_set:
                    item = get.result()
                    nxt = synth(item) if item is not None and not self._stop.is_set() else None
                    finished = await play
                else:
                    finished = play.result()
                    if not finished:
                        get.cancel()
                        break
                    item = await get
                    nxt = synth(item) if item is not None else None
                if not finished:
                    break
                cur = nxt
                if cur is not None and self.gap_s:
                    await asyncio.sleep(self.gap_s)
        finally:
            if self._stop.is_set():
                rep.stopped = True
                # when the device actually went quiet, if the sink knows; else when playback returned
                self._halted_at = getattr(self.sink, "halted_at", None) or time.monotonic()
                rep.stop_latency_s = max(0.0, self._halted_at - (self._stop_at or self._halted_at))
            prod.cancel()
            self.speaking = False
            self._emit("speak_end", stopped=rep.stopped)
        return rep

    async def speak(self, text: str) -> SpeechReport:
        from .speakable import speech_chunks
        return await self.speak_sentences(speech_chunks(text))
