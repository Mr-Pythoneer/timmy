# VoiceKit

Microphone → 16 kHz mono → energy endpointer + Apple `SpeechAnalyzer` / `SpeechTranscriber` → text.
The Timmy app depends on it by path. The API is `docs/phase6-contracts.md` §6.
Apple frameworks only, no network dependencies. It never writes audio to disk and never downloads a speech model.

```
Package.swift              library VoiceKit (platform macOS 14; VoiceCapture is @available(macOS 26)), executable voicekit-probe, tests
Sources/VoiceKit/
  VoiceCapture.swift       public API: VoiceCapture, AudioSource, VoiceResult, MicPermission, VoiceCaptureError; the capture run
  Endpointer.swift         port of core/src/timmy_core/voice/stt.py Endpointer (same constants and arithmetic)
  FixTimes.swift           port of stt.fix_times ("at 930" -> "at 9:30")
  Resampler.swift          AVAudioConverter wrapper (any PCM -> 16 kHz mono Float32, then -> analyzer format)
  AnalyzerSession.swift    SpeechAnalyzer glue, from app/SpeechCLI/Sources/timmy-stt/Session.swift
Sources/voicekit-probe/    file / bench / mic-status; WER.swift ports bench_apple.py normalize/wer
Tests/VoiceKitTests/       XCTest: endpointer (pinned to the Python results), fixTimes, resampler lengths, VoiceCapture over .file
```

## Use from the app

```swift
import VoiceKit

let capture = VoiceCapture()                       // Config(): silence 700 ms, max 30 s, pre-roll 300 ms, en-US
capture.onPartial = { text in bar.showPartial(text) }
capture.onLevel   = { level in dot.setLevel(level) }    // 0…1, ~20 Hz; 0 once capture stops
capture.onEnd     = { r in                               // once per start(), main queue
    switch r.reason {
    case .cancelled:        dot.state = .idle
    case .error(let msg):   log(msg); dot.flashError()
    default:                if r.text.isEmpty { dot.state = .idle } else { core.handle(r.text, modality: "voice") }
    }
}
// voice key: idle -> listen
if MicPermission.status() == .notDetermined { MicPermission.request { ok in /* start() again if ok */ } }
do { try capture.start() } catch { log(error); dot.flashError() }  // VoiceCaptureError.micPermission / .noInput / .busy / .engine
// voice key while listening -> capture.finish();  Esc -> capture.cancel()
```

- `start()` throws `.micPermission(status)` unless the status is `.authorized`, including `.notDetermined`. VoiceKit never triggers the prompt by itself: call `MicPermission.request` (from onboarding or the first key press), then `start()` again.
- Problems found after `start()` returns arrive as `onEnd(.error(message))`, with the mic already closed. Example: the en-US model is missing.
- `finish()` and `cancel()` after the run has ended do nothing. `isRunning` is true from a successful `start()` until `onEnd`.
- When onEnd fires, `lastDiagnostics` is already set. It has analyzer-ready time, speech start, partial count, capture end and delivery times: useful for `app.log`.

## How a run works

1. **Source.**
   - `.microphone`: an `AVAudioEngine` input tap in the hardware format.
   - `.file(URL)`: an `AVAudioFile` played in 20 ms chunks at real-time pace. The chunks are preceded by `Config.fileLeadInSeconds` (default 0) of low noise and followed by `Config.fileTailSeconds` (default 1.5) of it. The noise is uniform ±0.002, about −59 dBFS. Both lead and tail are additions to §6.
   - Both sources call the same `ingest(buffer)`.
2. **16 kHz.** `Resampler` turns any PCM format into 16 kHz mono Float32. It down-mixes multi-channel input and uses `primeMethod = .normal`, so 1 s in gives exactly 16000 frames.
3. **Frames.** The audio is cut into 20 ms frames (320 samples). Each frame goes to the `Endpointer` and to the level meter. The meter reports RMS over 50 ms, mapping −60…0 dBFS to 0…1.
4. **Analyzer.** Every frame also goes to the analyzer, **from the first frame on**. The analyzer gets `[.volatileResults]`, not `.fastResults` (per the timmy-stt A/B, that doubles WER).
   - Audio captured before the analyzer is ready is buffered in memory and fed once it is ready.
   - Volatile results become `onPartial`, after `fixTimes`, and only when the text changed.
5. **End.** A run ends on the endpointer's `.end` (→ `.endpoint`) or `.max` (→ `.maxLength`). It also ends on `finish()`, a device change or an exhausted file (→ `.finished`), and on `cancel()` (→ `.cancelled`, returned at once with no text).
   - The source stops at once: the tap is removed and the engine stopped, or the file timer is cancelled.
   - Then `finalizeAndFinishThroughEndOfInput()` runs.
   - `onEnd` gets the text after `fixTimes`, plus `audioSeconds` and `finalizeSeconds` (end of capture → final text).

### Why every frame goes to the analyzer (pre-roll)

The first version gated the analyzer: it fed only the 300 ms pre-roll and what came after the detected speech start, like the Python core does for whisper. That loses words whenever the endpointer's noise floor is seeded by speech.

This happens because the floor starts at the first frame's energy, which is the same in Python. `c05_samantha` with no lead-in came out as "my email". Apple's model copes well with silence, so VoiceKit streams everything and uses the endpointer only to decide when to stop.

`Config.preRollMs` still sizes the endpointer's pre-roll (`Endpointer.preRoll`), but it no longer trims what the analyzer hears.

## Threading

- **Callbacks.** `onPartial`, `onLevel` and `onEnd` always run on the main queue. Everything VoiceKit dispatches to main comes from one serial queue, in order, so no partial or level arrives after `onEnd`. Callbacks from a previous run are dropped once a new `start()` begins.
- **Run state.** It lives on a private serial queue (`VoiceKit.capture`).
  - The audio tap and the file feeder convert to 16 kHz on their own thread, then hop to that queue.
  - The analyzer runs in Swift concurrency tasks.
- **Which thread to call from.**
  - Call `start()` on the main thread. It is synchronous; the model attaches in the background, typically in 0.05–0.3 s warm and about 0.7 s cold.
  - `finish()` and `cancel()` are safe from any thread.
- **Releasing the object.** If the `VoiceCapture` is released mid-run, it closes the mic synchronously and delivers nothing.

## Probe (no microphone, ever)

```sh
swift build -c release --arch arm64                         # in app/VoiceKit
.build/release/voicekit-probe file ~/timmy-sandbox/voice-clips/c05_samantha.wav --lead-in 0.5 --partials
.build/release/voicekit-probe bench --lead-in 0.5,0 --out ../../docs/measurements/2026-12-21-voicekit.json
.build/release/voicekit-probe mic-status                     # AVCaptureDevice.authorizationStatus only (read-only)
swift test                                                   # 23 tests; the VoiceCapture ones need macOS 26 + the en-US model
```

`file` prints one JSON line with these fields:
- `text`, `reason`, `audio_s`, `finalize_s`
- `end_after_last_sample_s`: last real sample of the file → onEnd
- `endpoint_delay_s`: last real sample → capture stopped
- `speech_start_s`, `analyzer_ready_s`, `partials`, `first_partial_s`

The probe runs unsigned (the linker's ad-hoc signature only). SpeechAnalyzer needed no entitlement, Info.plist or prompt, as with timmy-stt.

Results: `docs/measurements/2026-12-21-voicekit.md`.
