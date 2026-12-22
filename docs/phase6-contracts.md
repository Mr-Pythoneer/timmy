# Phase 6 contracts: Timmy.app shell (2026-12-21)

Binding for everyone working on Phase 6. Spec: §10 (hotkeys), §11.1 (dot), §12 (modality), §13 (confirmations), PLAN §4/§10.
Acceptance: the dot reflects live agent states; both hotkeys work on the user's Mac; idle CPU ≈ 0 (measured).

## 1. Identity (do not change)

- **Bundle id:** `io.github.mrpythoneer.timmy`. **Signing:** the first "Apple Development" identity by SHA-1, hardened runtime, `Timmy.entitlements` (apple-events + audio-input).
  TCC keys Accessibility / Screen Recording / Input Monitoring grants to these. Changing either loses the user's grants.
- **App:** the Bridge grows into **`Timmy.app`**: `CFBundleName`/`CFBundleDisplayName` "Timmy", executable `Timmy`.
  - Source dir stays `app/Bridge/Sources/TimmyBridge` (no churn); the SwiftPM product/executable becomes `Timmy`.
  - Build output `app/Bridge/build/Timmy.app`. `app/Bridge/install.sh` copies it to **`~/Applications/Timmy.app`** (never /Applications, no sudo).
- **Bridge RPC on `~/.timmy/run/bridge.sock` stays byte-for-byte compatible** (Server/ and Services/ untouched except where noted).
- **No idle quit** when launched normally (it is the always-running hotkey listener). `-idleQuitSeconds N` still works when passed explicitly.
- `NSMicrophoneUsageDescription` and `NSSpeechRecognitionUsageDescription` are in Info.plist.
- Launch at login: `SMAppService.mainApp`, ON by default (approved 2026-12-20), toggle in Settings.

## 2. Core lifecycle (app side)

- The app talks to the core over `~/.timmy/run/core.sock` (docs/ipc.md, protocol v1, NDJSON).
- **Spawn on first use:** if the socket doesn't answer `ping`, run
  `<uv> run --project <coreDir> timmy-core serve` with cwd `<coreDir>`, stdout+stderr appended to `~/.timmy/logs/core.log`.
  - `<uv>`: first existing of `/opt/homebrew/bin/uv`, `~/.local/bin/uv`, `/usr/local/bin/uv`.
  - `<coreDir>`: UserDefaults `coreDir`, default `~/timmy/core`.
  - PATH for the child: `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin` + `~/.local/bin`.
  - Wait up to 20 s for `ping`. The child is detached in spirit: the app never kills it except via `shutdown` on Quit.
- **Changed in Phase 9 (D-56):** closing Timmy sends `shutdown`, and so does 30 s with nothing on screen. The rule below only applies while the panel is open.
- **Disconnect when idle:** 30 s after the last activity (no running request, no speech, no open confirm/takeover) the app closes its connection so the core's own `ipc.idle_exit_s` (600 s) can run. Reconnect on next use.
- Quit Timmy → send `shutdown` if connected.

## 3. Core IPC additions (core side; additive, still v1)

- `handle` gains optional param **`muted`** (bool, default false). Muted voice requests are shown, not spoken.
- After a `handle` with `modality:"voice"` whose reply has `spoken:true` and not muted, the core **speaks the reply** (Kokoro, `voice.speakable.spoken_text(summary or text)`), **after** sending the reply message:
  - event **`speech_start`** `{text, req}`
  - event **`speech_end`** `{req, stopped: bool, stop_latency_s: float|null, first_audio_s: float|null}`
- New method **`stop_speech`** → `{"stopped": bool}`. Barge-in. `stop` also stops speech.
- `status.result.speaking` (bool).
- Only one utterance plays at a time; a new `handle` stops any speech first.

## 4. Dot states (§11.1) and what drives them

| State | Cue (non-color in brackets) | Driven by |
|---|---|---|
| idle | dim, static, no animation [small filled dot] | nothing running |
| listening | soft fast pulse [dot grows] | app mic open |
| thinking | slow breathing [opacity breathes] | `handle` sent; `route`, `plan`, `thinking`, `chat_token`, `tool_result` |
| acting | pulse + ring [ring] | `tool_call` (until `tool_result`) |
| speaking | waveform-like pulse [irregular scale] | `speech_start` → `speech_end` |
| needs you | amber attention pulse [rounded square] | `confirm` ask (has `confirm_id`), `takeover_request`, `needs_user` → until `confirm_closed`/`takeover_closed` |
| error | red, brief (~2.5 s) then idle [hollow ring] | error reply (not `stopped`), `error` event at top level, core spawn failure |

Priority when several apply: needs you > speaking > listening > acting > thinking > error > idle.
Core Animation only (CABasicAnimation / CAKeyframeAnimation on CAShapeLayers); **idle removes all animations** (zero CPU). Colors follow the menu bar appearance.

## 5. Hotkeys (§10)

- Read `hotkeys:` from `~/.timmy/config.yaml` if present (flat `key: value` lines under the top-level key), else defaults:
  `voice: cmd+f4` (user choice D-28; fallback `ctrl+opt+space`), `text: double_tap_cmd` (`window_ms: 350`), `stop: ctrl+opt+escape`.
  UserDefaults overrides set from Settings win over the file.
- Syntax: modifiers `cmd ctrl opt|alt shift fn` + key name (`f1`…`f12`, `space`, `escape`, letters, digits), joined by `+`.
- **Listen-only** `CGEventTap` (`.listenOnly`) on keyDown/keyUp/flagsChanged. Never swallow keys. If the tap is disabled by timeout/user input, re-enable it.
- Voice key: idle → listen; listening → stop & send; speaking → `stop_speech` (barge-in, no new listen); thinking/acting → ignored (dot already shows work).
- Esc while listening → discard. Esc while the text input is open → cancel (handled by the panel).
- Double-tap ⌘: press-release-press-release of the **same** Command key within `window_ms`, no other key or modifier in between; ignored while Timmy's own text field is key.
- Stop key: `stop` to core + local cancel of listening + hide transient UI; logged in `~/.timmy/logs/app.log`.

## 6. Voice capture module (`app/VoiceKit`, a separate SwiftPM package the app depends on by path)

```swift
@available(macOS 26.0, *)
public final class VoiceCapture {
    public struct Config { public var silenceMs = 700; public var maxSeconds = 30.0; public var preRollMs = 300; public var locale = "en-US" }
    public init(config: Config = .init())
    public var onPartial: ((String) -> Void)?          // main queue
    public var onLevel: ((Float) -> Void)?             // 0…1, ~20 Hz, main queue
    public var onEnd: ((VoiceResult) -> Void)?         // main queue, exactly once per start()
    public func start(source: AudioSource = .microphone) throws   // throws if mic permission denied / no input
    public func finish()   // user pressed the key again: stop capture, finalize
    public func cancel()   // Esc: stop, discard, onEnd(.cancelled)
}
public enum AudioSource { case microphone; case file(URL) }   // .file plays a WAV through the same pipeline at real-time pace (tests)
public struct VoiceResult { public enum Reason { case endpoint, maxLength, finished, cancelled, error(String) }
                            public let text: String; public let reason: Reason; public let audioSeconds: Double; public let finalizeSeconds: Double }
public enum MicPermission { public static func status() -> AVAuthorizationStatus; public static func request(_ done: @escaping (Bool) -> Void) }
```
- AVAudioEngine input → 16 kHz mono → Apple `SpeechAnalyzer` + `SpeechTranscriber` (reuse `app/SpeechCLI/Sources/timmy-stt/Session.swift` glue) with volatile results for partials.
- Energy endpointer with adaptive noise floor, same constants as `core/src/timmy_core/voice/stt.py` `Endpointer` (ratio 3.5, silence 700 ms, min speech 200 ms, max 30 s, pre-roll 300 ms).
- Fix-up of spoken times ("at 930" → "at 9:30") as in `stt.fix_times`.
- **Audio is never written to disk.** Mic is closed the moment capture ends.

## 7. Transient UI in Phase 6 (plain material; Phase 8 replaces the look with Liquid Glass)

- **Top-center bar** (non-activating `NSPanel`, below the menu bar, clear of the notch via `safeAreaInsets`, `.canJoinAllSpaces`/`.fullScreenAuxiliary`): shows listening partials, the text input (double-tap ⌘; Enter sends, Esc cancels), status line while working, and the answer (auto-dismiss, hover pauses, click/Esc dismisses).
- **Confirmation card**: `plain`, tier, `source` warning, Allow / Deny buttons, countdown from `timeout_s`; Tier 3 (`require_click`) click only. No answer → the core denies. Dismiss on `confirm_closed`.
- **Takeover card**: reason + url, "I'm done" (`takeover_done`) / "Give up" (`cancel:true`).
- **Dot click**: a small activity panel (event log of the current/last run, Stop button). Phase 7 grows this into the full panel.
- **Right-click menu**: Stop, Mute (checkmark), Settings…, Open logs, Quit.
- **Onboarding** (first run, and from Settings): each permission (Accessibility, Input Monitoring, Screen Recording, Microphone, Automation) with live status and an "Open System Settings" button; the hotkeys and how F-keys behave (`com.apple.keyboard.fnState`), the ⌘F5/VoiceOver note if the user picks F5; launch at login toggle.
- **Settings**: voice hotkey (cmd+f4 / ctrl+opt+space / cmd+f5), mute, always silent (sends `muted:true` on every voice request), launch at login, core folder, re-run onboarding.

## 8. Verification rules

- Never open the mic or play audio aloud without the user present; hotkey tests may inject only: double-tap ⌘, the voice key with mic disabled (`-voiceDryRun YES`), Esc, and the stop key.
- Idle CPU: measure `ps -o %cpu` and `top -l` samples over ≥ 60 s with the app idle; report in `docs/measurements/2026-12-21-app-idle.md`.
