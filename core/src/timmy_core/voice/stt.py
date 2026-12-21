"""Speech in (spec §9.1).

Engines take 16 kHz mono float32 audio and return text:
- WhisperServerEngine: whisper.cpp's `whisper-server` (MIT), kept running on 127.0.0.1 while voice is in use
  so the model stays loaded; Silero VAD v6.2.0 (built into whisper.cpp) trims silence before decoding.
- AppleEngine: `timmy-stt` (app/SpeechCLI), Apple's on-device SpeechAnalyzer + SpeechTranscriber (D-06).
- FakeEngine: tests.

`Endpointer` decides when the user stopped talking, live, from 20 ms frames: an energy detector with an
adaptive noise floor and a hangover. It only has to find the END of speech after a push-to-talk press, which
is the easy half of VAD; Silero (whisper) or Apple's SpeechDetector (Phase 6 app) then trims the clip.
Audio stays in memory; nothing is written to disk except a temp WAV for whisper-server, deleted at once.
"""
from __future__ import annotations

import io
import os
import shutil
import socket
import subprocess
import time
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

RATE = 16000
WHISPER_DIR = Path("~/.timmy/models/whisper").expanduser()


@dataclass
class Transcript:
    text: str
    elapsed_s: float           # from "audio complete" to text
    audio_s: float
    engine: str


def wav_bytes(audio: np.ndarray, rate: int = RATE) -> bytes:
    pcm = np.clip(audio, -1, 1)
    pcm = (pcm * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def read_wav(path: str | Path) -> np.ndarray:
    import soundfile as sf
    a, sr = sf.read(str(path), dtype="float32")
    if a.ndim > 1:
        a = a.mean(axis=1)
    if sr != RATE:
        n = int(len(a) * RATE / sr)
        a = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype(np.float32)
    return a


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class STTEngine:
    name = "stt"

    def transcribe(self, audio: np.ndarray) -> Transcript:
        raise NotImplementedError

    def close(self) -> None:
        pass


class WhisperServerEngine(STTEngine):
    name = "whisper"

    def __init__(self, model: str = "small.en-q5_1", vad: bool = True, threads: int = 4,
                 model_dir: Path = WHISPER_DIR, prompt: str | None = None):
        self.prompt = prompt          # vocabulary hint (whisper's initial prompt)
        self.model_path = model_dir / f"ggml-{model}.bin"
        self.vad_path = model_dir / "ggml-silero-v6.2.0.bin"
        self.vad, self.threads, self.model = vad, threads, model
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.name = f"whisper-{model}"

    def start(self, timeout: float = 30) -> None:
        if self.proc and self.proc.poll() is None:
            return
        exe = shutil.which("whisper-server")
        if not exe:
            raise RuntimeError("whisper-server isn't installed (brew install whisper-cpp)")
        self.port = _free_port()
        cmd = [exe, "-m", str(self.model_path), "--host", "127.0.0.1", "--port", str(self.port),
               "-t", str(self.threads), "-l", "en", "-nt"]
        if self.vad and self.vad_path.exists():
            cmd += ["--vad", "-vm", str(self.vad_path)]
        log = open(Path("~/.timmy/logs").expanduser() / "whisper-server.log", "ab")
        self.proc = subprocess.Popen(cmd, stdout=log, stderr=log)
        import httpx
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.proc.poll() is not None:
                raise RuntimeError("whisper-server exited; see ~/.timmy/logs/whisper-server.log")
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/", timeout=1).status_code < 500:
                    return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("whisper-server didn't start in time")

    def transcribe(self, audio: np.ndarray) -> Transcript:
        import httpx
        self.start()
        data = wav_bytes(audio)
        t0 = time.monotonic()
        r = httpx.post(f"http://127.0.0.1:{self.port}/inference",
                       files={"file": ("a.wav", data, "audio/wav")},
                       data={"response_format": "json", "temperature": "0.0",
                             **({"prompt": self.prompt} if self.prompt else {})}, timeout=120)
        r.raise_for_status()
        text = " ".join(str(r.json().get("text", "")).split())
        return Transcript(text=fix_times(_clean(text)), elapsed_s=time.monotonic() - t0, audio_s=len(audio) / RATE,
                          engine=self.name)

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


class AppleEngine(STTEngine):
    """Apple SpeechAnalyzer via the `timmy-stt` helper (app/SpeechCLI). Streams PCM on stdin; the finalize
    time after the last sample is what we report, matching how the app will feed it live."""
    name = "apple"

    def __init__(self, exe: str | Path | None = None):
        self.exe = str(exe or _find_timmy_stt() or "")

    def available(self) -> bool:
        return bool(self.exe) and Path(self.exe).exists()

    def transcribe(self, audio: np.ndarray) -> Transcript:
        import json
        if not self.available():
            raise RuntimeError("timmy-stt isn't built (app/SpeechCLI)")
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
        t0 = time.monotonic()
        out = subprocess.run([self.exe, "stream", "--rate", str(RATE)], input=pcm, capture_output=True,
                             timeout=120)
        lines = [json.loads(x) for x in out.stdout.decode().splitlines() if x.strip().startswith("{")]
        final = next((x for x in reversed(lines) if "text" in x), {})
        el = float(final.get("finalize_s", time.monotonic() - t0))
        return Transcript(text=fix_times(_clean(final.get("text", ""))), elapsed_s=el, audio_s=len(audio) / RATE,
                          engine=self.name)


def _find_timmy_stt() -> str | None:
    from ..config import REPO_ROOT
    for p in [REPO_ROOT / "app/SpeechCLI/build/timmy-stt", REPO_ROOT / "app/SpeechCLI/.build/release/timmy-stt",
              Path("~/.timmy/bin/timmy-stt").expanduser()]:
        if p.exists():
            return str(p)
    return shutil.which("timmy-stt")


class FakeEngine(STTEngine):
    name = "fake"

    def __init__(self, text: str = "hello", delay_s: float = 0.0):
        self.text, self.delay_s = text, delay_s

    def transcribe(self, audio: np.ndarray) -> Transcript:
        time.sleep(self.delay_s)
        return Transcript(self.text, self.delay_s, len(audio) / RATE, "fake")


def fix_times(text: str) -> str:
    """Apple writes spoken times as "at 930" or "at 7.15"; make them "at 9:30" / "at 7:15" so the tools and the
    calendar drawer read them right. Only after at/by/until/from/to, and only valid clock times."""
    import re

    def hm(m):
        h, mm = int(m.group(2)), int(m.group(3))
        return f"{m.group(1)}{h}:{mm:02d}" if h <= 23 and mm < 60 else m.group(0)
    text = re.sub(r"\b((?:at|by|until|till|from|to|for)\s+)(\d{1,2})[.]?(\d{2})(?!\d)", hm, text, flags=re.I)
    return text


def _clean(text: str) -> str:
    t = " ".join((text or "").split())
    # whisper's non-speech tags
    for tag in ("[BLANK_AUDIO]", "[Music]", "(music)", "[MUSIC]", "[silence]", "(silence)"):
        t = t.replace(tag, "")
    return t.strip()


def make_stt(cfg: Any = None) -> STTEngine:
    d = getattr(cfg, "data", cfg) or {}
    stt = ((d.get("roles") or {}).get("stt") or {}) if isinstance(d, dict) else {}
    eng = str(stt.get("engine", "apple"))
    if eng == "apple":
        a = AppleEngine()
        if a.available():
            return a
    return WhisperServerEngine(model=str(stt.get("whisper_model", "small.en-q5_1")))


# ---------------------------------------------------------------- end of speech

class Endpointer:
    """Push-to-talk endpointing over 20 ms frames.

    feed(frame) -> None | "speech" (speech began) | "end" (silence after speech) | "max" (length cap).
    The noise floor adapts during the first 300 ms and in pauses; speech = energy > floor × 3.5 (≈ +11 dB) and
    above an absolute minimum. `end` needs `silence_ms` of quiet after at least `min_speech_ms` of speech.
    `pre_roll_ms` of audio before the detected start is kept so first words aren't clipped."""

    def __init__(self, *, rate: int = RATE, frame_ms: int = 20, silence_ms: int = 700, min_speech_ms: int = 200,
                 max_s: float = 30.0, pre_roll_ms: int = 300, ratio: float = 3.5, floor_min: float = 1e-4):
        self.rate, self.frame = rate, int(rate * frame_ms / 1000)
        self.frame_ms = frame_ms
        self.silence_frames = silence_ms // frame_ms
        self.min_speech_frames = max(1, min_speech_ms // frame_ms)
        self.max_frames = int(max_s * 1000 / frame_ms)
        self.ratio, self.floor_min = ratio, floor_min
        self.pre = deque(maxlen=max(1, pre_roll_ms // frame_ms))
        self.reset()

    fast_fall = True

    def reset(self) -> None:
        self.floor = None
        self.frames = 0
        self.speech_frames = 0
        self.quiet_run = 0
        self.started = False
        self.kept: list[np.ndarray] = []
        self.pre.clear()

    def _energy(self, f: np.ndarray) -> float:
        return float(np.sqrt(np.mean(np.square(f, dtype=np.float64)))) if len(f) else 0.0

    def feed(self, frame: np.ndarray) -> str | None:
        self.frames += 1
        e = self._energy(frame)
        if self.floor is None:
            self.floor = max(e, self.floor_min)
        elif e < self.floor and self.fast_fall:
            # The floor falls fast and rises slowly. If the user was already talking in the first frame, the
            # seed is speech; without this the start was missed on 22/66 clips and 3 were cut off mid-sentence
            # (VoiceKit bench 2026-12-21). The first dip between words now pulls it down to the room's level.
            self.floor = max(self.floor_min, 0.3 * self.floor + 0.7 * e)
        loud = e > max(self.floor * self.ratio, self.floor_min * 30)
        if not loud:                                    # adapt the floor in quiet frames only
            self.floor = 0.95 * self.floor + 0.05 * max(e, self.floor_min)
        if not self.started:
            self.pre.append(frame)
            if loud:
                self.speech_frames += 1
                if self.speech_frames >= self.min_speech_frames:
                    self.started = True
                    self.kept = list(self.pre)
                    self.quiet_run = 0
                    return "speech"
            else:
                self.speech_frames = 0
            if self.frames >= self.max_frames:
                return "max"
            return None
        self.kept.append(frame)
        if loud:
            self.quiet_run = 0
        else:
            self.quiet_run += 1
            if self.quiet_run >= self.silence_frames:
                return "end"
        if self.frames >= self.max_frames:
            return "max"
        return None

    def audio(self) -> np.ndarray:
        """The utterance: pre-roll + speech, minus most of the trailing silence."""
        if not self.kept:
            return np.zeros(0, dtype=np.float32)
        keep = len(self.kept) - max(0, self.quiet_run - 10)     # leave 200 ms of tail
        return np.concatenate(self.kept[:keep]).astype(np.float32)

    def frames_of(self, audio: np.ndarray):
        for i in range(0, len(audio) - self.frame + 1, self.frame):
            yield audio[i:i + self.frame]
