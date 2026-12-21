"""Push-to-talk state machine (spec §9, §10). Pure logic: events in, actions out, so the CLI here and the Swift
app in Phase 6 behave the same and every rule is unit-tested.

States: idle → listening → transcribing → thinking → speaking → idle.

Events and what they do:
- talk (the voice hotkey, Cmd+F4 by default)
    idle: open the mic, start listening
    listening: stop listening, transcribe (the "press again to stop" path)
    speaking: barge-in, stop speech at once, back to idle (the mic stays closed; press again to talk)
    transcribing/thinking: ignored (one request at a time; Stop cancels)
- vad_end / max_length (while listening): same as pressing talk again
- esc: listening → discard the audio, idle; speaking → barge-in; elsewhere ignored
- transcript(text): transcribing → thinking (send text with modality=voice); empty text → idle ("didn't catch that")
- reply(text, speak): thinking → speaking if speak (modality rule), else idle
- speech_done: speaking → idle
- stop (emergency hotkey / Stop button): anything → idle; cancel the agent, stop speech, close the mic
- text_submit(text): a typed request (double-tap Cmd); never spoken, allowed only when idle

The mic is open only in `listening`, never while speaking (no feedback loop).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class S(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    TRANSCRIBING = "transcribing"
    THINKING = "thinking"
    SPEAKING = "speaking"


@dataclass
class Action:
    kind: str                 # open_mic, close_mic, discard_audio, transcribe, handle, speak, stop_speech,
                              # cancel_agent, show, ignored
    data: dict = field(default_factory=dict)


class PushToTalk:
    def __init__(self):
        self.state = S.IDLE
        self.modality: str | None = None
        self.history: list[tuple[str, str, str]] = []      # (event, from, to)

    @property
    def mic_open(self) -> bool:
        return self.state == S.LISTENING

    def _go(self, ev: str, to: S) -> None:
        self.history.append((ev, self.state.value, to.value))
        self.state = to

    def handle(self, event: str, **data) -> list[Action]:
        st = self.state
        A = Action
        if event == "stop":
            out = []
            if st == S.LISTENING:
                out += [A("close_mic"), A("discard_audio")]
            if st in (S.TRANSCRIBING, S.THINKING):
                out.append(A("cancel_agent"))
            if st == S.SPEAKING:
                out.append(A("stop_speech"))
            self._go(event, S.IDLE)
            return out + [A("show", {"text": "Stopped."})]

        if event == "talk":
            if st == S.IDLE:
                self.modality = "voice"
                self._go(event, S.LISTENING)
                return [A("open_mic")]
            if st == S.LISTENING:
                self._go(event, S.TRANSCRIBING)
                return [A("close_mic"), A("transcribe")]
            if st == S.SPEAKING:
                self._go(event, S.IDLE)
                return [A("stop_speech")]
            return [A("ignored", {"why": f"busy ({st.value})"})]

        if event in ("vad_end", "max_length"):
            if st == S.LISTENING:
                self._go(event, S.TRANSCRIBING)
                return [A("close_mic"), A("transcribe")]
            return [A("ignored", {"why": f"{event} while {st.value}"})]

        if event == "esc":
            if st == S.LISTENING:
                self._go(event, S.IDLE)
                return [A("close_mic"), A("discard_audio")]
            if st == S.SPEAKING:
                self._go(event, S.IDLE)
                return [A("stop_speech")]
            return [A("ignored", {"why": f"esc while {st.value}"})]

        if event == "transcript":
            if st != S.TRANSCRIBING:
                return [A("ignored", {"why": "transcript arrived late"})]
            text = str(data.get("text") or "").strip()
            if not text:
                self._go(event, S.IDLE)
                return [A("show", {"text": "I didn't catch that."})]
            self._go(event, S.THINKING)
            return [A("show", {"heard": text}), A("handle", {"text": text, "modality": "voice"})]

        if event == "text_submit":
            if st != S.IDLE:
                return [A("ignored", {"why": f"busy ({st.value})"})]
            self.modality = "text"
            self._go(event, S.THINKING)
            return [A("handle", {"text": str(data.get("text") or ""), "modality": "text"})]

        if event == "reply":
            if st != S.THINKING:
                return [A("ignored", {"why": "reply after stop"})]
            out = [A("show", {"text": data.get("text", "")})]
            if data.get("speak"):
                self._go(event, S.SPEAKING)
                return out + [A("speak", {"text": data.get("spoken") or data.get("text", "")})]
            self._go(event, S.IDLE)
            return out

        if event == "speech_done":
            if st == S.SPEAKING:
                self._go(event, S.IDLE)
            return []

        return [A("ignored", {"why": f"unknown event {event}"})]
