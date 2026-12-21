# Phase 5 report: voice (2026-12-21)

**Acceptance (spec):** "latency numbers recorded; modality rule tests pass."
- **Latency numbers:** recorded below and in `2026-12-21-voice.json`, `2026-12-21-voice-e2e.json` and `2026-12-21-stt-apple.json`.
- **Modality rule:** 8 parametrised tests plus a test that the session uses the rule. Voice is spoken + typed; text is typed only, whatever the config; `always_silent` and mute silence voice.
- **Test suite:** 27 voice tests; 1,680 tests overall pass.

**What was measured.** The clips are synthetic (22 assistant phrases × 3 macOS voices). No microphone was used, because the mic will belong to Timmy.app (Phase 6). **Real-voice accuracy is not measured yet.**

## What was built (`core/src/timmy_core/voice/`, `app/SpeechCLI/`)

| Piece | What it does |
|---|---|
| `modality.py` | Spec §12 in one place: should_speak(modality, cfg, muted). |
| `speakable.py` | Rule-based spoken rewrite: drops code blocks, turns URLs into "a link to example.com" and paths into the file name; strips markdown and emoji; caps length ("the rest is on screen"). Also sentence splitting that keeps 84.20 and Dr. together, a streaming splitter, and a faster first chunk. |
| `tts.py` | Kokoro and `say` engines. The Speaker makes sentence n+1 while n plays, starts before the reply is finished, and barge-in silences the next 20 ms block. |
| `stt.py` | Apple engine (`timmy-stt`), whisper-server engine (warm, 127.0.0.1, Silero VAD), end-of-speech detector (300 ms pre-roll, 700 ms silence, 30 s cap), and time fix-up ("at 930" → "at 9:30"). |
| `ptt.py` | Push-to-talk state machine: idle → listening → transcribing → thinking → speaking. Pressing the hotkey again or a pause ends listening; Esc discards; the hotkey or Esc while speaking interrupts; Stop works from any state. The mic is never open while speaking. |
| `cli.py` | `timmy-core voice say / transcribe / listen / ask`. |
| `app/SpeechCLI` (`timmy-stt`) | Apple SpeechAnalyzer + SpeechTranscriber, signed; `check` / `file` / `stream`. No permission prompt and no download needed. |
| `skills/timers` | set/list/cancel timers (a detached sleep → notification + sound). Added after the end-to-end test showed "set a timer" took 188 s with no tool for it. |

## Numbers (M4 Air)

### Speech to text, measured from end of audio (66 clips, same scorer for all)

| Engine | Median | p90 | Word error rate | Exact matches |
|---|---|---|---|---|
| **Apple SpeechAnalyzer (stream)** | **0.06 s** | 0.10 s | **2.2 %** | 57/66 |
| whisper small.en | 0.30 s | 0.31 s | 3.7 % | 55/66 |
| whisper small.en + vocabulary hint | 0.31 s | 0.40 s | 6.0 % (worse) | 52/66 |
| whisper base.en | 0.12 s | 0.16 s | 7.1 % | 49/66 |

End-of-speech detection fires 0.5–0.7 s after the last word. That's the silence wait (700 ms, configurable), and it is the biggest single piece of voice latency.

### Speech out

- **Kokoro, first audio:** median 0.28 s; worst 1.7 s on a reply that opens with a long path, which is why long first sentences are now split.
- **Real-time factor:** 0.2–0.3.
- **macOS `say`:** 1.95 s to first audio, so it stays the fallback.
- **Barge-in:** silent within 3–13 ms once the device is running; the first open of the output device can add 0.1–0.5 s.

### End to end, from "stopped talking" to Timmy's first spoken word

Apple STT; includes the 0.7 s silence wait; dry run.

| Request | Path | Total |
|---|---|---|
| "How do I say thank you in Spanish?" | chat | **2.2 s** |
| "What's 240 divided by 6?" | chat | **1.8 s** |
| "What's my battery at?" | tool (system-info pre-opened) | 12.7 s |
| "Set a timer for 25 minutes" | tool (timers) | 13.4 s (was 188 s before the timers skill) |
| "Schedule a meeting at 9:30 tomorrow" | tool (calendar) | 25.0 s |
| "Check my email" | tool (Mail AppleScript) | 51.7 s (Mail is slow to answer scripts when cold) |

**The voice layer adds under 1.5 s.** The rest is the tool agent: 0.3 s for speech-to-text, 0.2–0.9 s to first audio, and 0.7 s of endpointing.

## Bugs found by the end-to-end run, and fixed

1. **Model loads failed after an eviction.** The first tool request after a chat reply failed with "not enough free memory" by 0.08 GB. Evicting the chat model was right, but free memory was re-read before macOS released it. The manager now waits briefly after an unload (`_settle`), with a regression test.
2. **Chat replies leaked `</think>`** and repeated the answer. They are now stripped, with tests.
3. **The timer drawer's example label "Pasta"** was copied into a real timer. The example no longer suggests a label.
4. **whisper writes "9.30"** as well as Apple's "930". Both pass through `fix_times`.

## Not done / honest gaps

- **Real microphone:** no accuracy or latency measured on real speech. `timmy-core voice listen` and `voice ask` are written but were run only on files, because the mic needs the user. They will be measured in Phase 6.
- **Phonon-31m voice** needs the `ptts` runtime, which isn't installed (a new download, so asking first). Pocket TTS is gated (the user accepts its terms) and was not fetched.
- **Voice:** the user picked #1, am_puck, for now (`roles.tts.voice` changes it).
- **Tool-path latency (12–50 s)** dominates voice requests. Pre-opening drawers (D-25) helped; the next lever is a spoken "on it" plus progress in the result bar (Phase 8), and faster Mail access.
- **Maths on the chat path:** "What's 240 divided by 6" went to the chat model, which answered correctly. Arithmetic would be safer on the tool path with `calc`; that's a router tweak for later.
