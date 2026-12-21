# Phase 6 report: Timmy.app shell (2026-12-21)

**Acceptance (spec):** "dot reflects live agent states; both hotkeys work on my Mac; idle CPU ≈ 0."

| Criterion | Result |
|---|---|
| Dot reflects live states | All 7 states; driven by core events through a pure, unit-tested state machine. The user watched it through a real voice run. |
| Both hotkeys on the user's Mac | ⌘F4 voice and double-tap ⌘ text, used by the user at 16:14–16:15 ("All worked"). Logged in `~/.timmy/logs/app.log`. |
| Idle CPU ≈ 0 | 0.01 s of CPU in 60 s (0.00 % average), RSS 47.8 MB (target < 50 MB). See `2026-12-21-app-idle.md`. |

## What was built

**Timmy.app** (`app/Bridge`, installed to `~/Applications/Timmy.app` by `install.sh`)
- **Identity:** the Phase 2 bridge, renamed, with the same bundle id and signature, so every existing permission grant carried over. The designated requirement was compared with `codesign -d -r-`. Launch at login uses `SMAppService.mainApp` and is on.
- **Dot:** `NSStatusItem` drawn with Core Animation. Idle has no animation at all. Each state also has a shape cue (ring, rounded square, hollow ring), not just a colour.
- **Hotkeys:** a listen-only `CGEventTap`, read from `~/.timmy/config.yaml` with Settings overrides:
  - voice ⌘F4 (fallback ⌃⌥Space);
  - text: double-tap ⌘ (same key, ≤ 350 ms, nothing in between);
  - stop: ⌃⌥⎋, checked free of macOS symbolic hotkeys and Hammerspoon.
- **Core client:** starts `timmy-core serve` on first use (measured: connected 2.0 s after spawn). It disconnects after 30 s idle, so the core's own 600 s idle exit can run.
- **Transient UI** (plain material; Phase 8 restyles it as Liquid Glass, see D-32):
  - top-centre bar: partial transcript, text input, status line, answer;
  - confirmation card: countdown, Tier 3 click-only, untrusted-source warning, **Always allow this kind** (D-33);
  - takeover card;
  - activity panel (dot click);
  - right-click menu: Stop, Mute, Settings…, Open logs, Quit;
  - onboarding with live permission status;
  - Settings.
- **Allow and "I'm done" accept only real hardware clicks**, and only after the card has been visible for 0.8 s. A synthetic click, including Timmy's own `input_click`, can't approve its own question.

**VoiceKit** (`app/VoiceKit`)
- Pipeline: AVAudioEngine → 16 kHz → Apple SpeechAnalyzer + SpeechTranscriber.
- Endpointer ported from Python, now with a fast-falling floor (D-34).
- Spoken times fixed up ("930" → "9:30").
- Audio is never written to disk.

**Core (Python)**
- Voice replies are spoken after the reply is sent: `speech_start` / `speech_end`.
- `stop_speech` for barge-in, and `handle` takes `muted`.
- Remembered "always allow" answers (D-33).
- `fs_trash` takes a list of paths.

**Spike**
- SwiftUI `.glassEffect` in a non-activating panel looks right while another app is active (D-32).

## Measured on the user's first real run (Roblox running; cold start)

| Step | Time |
|---|---|
| ⌘F4 → mic permission prompt → granted | 1.5 s (one time only) |
| Listening, ended by the endpointer | 5.6 s of audio, 21 characters |
| Stopped talking → core spawned and connected | 2.0 s (cold) |
| → Battery answer ready (tool path, models loading cold) | 16.9 s after the user stopped talking |
| Reply → first spoken audio | 0.69 s (Kokoro loading on first use) |
| Text "what's 2 plus 2" (chat path, warm) | 2.8 s, not spoken (modality rule) |

## Tests

- **App logic:** 57 tests (hotkeys, double-tap rules, wire format, state machine).
- **VoiceKit:** 23 tests (endpointer pinned to Python, resampler, capture over files).
- **Core:** 1,693 tests (adds speech IPC and always-allow).

## Not verified / known gaps

- **Barge-in:** the voice key while Timmy is speaking. It's covered by core tests (stop within one 20 ms block), but the user's run doesn't show it in the log.
- **Partial transcript:** for short phrases Apple sends text only at the end, so live words appear only on utterances longer than about 4 s.
- **Windows over a full-screen game:** Settings and onboarding can open on another Space, and the menu-bar dot is hidden while the game owns the screen.
- **Activity panel route:** the app logs `route=?`. The reply's `route` is an object, not a string; it's cosmetic, and will be fixed in Phase 7 with the panel.
- **VoiceKit latency:** the bench ran on a machine with a load average of 10–60. Re-run `voicekit-probe bench` when the machine is idle.
- **Minimum macOS** is now 26, because VoiceKit needs SpeechAnalyzer.
