# timmy-stt (Apple on-device speech-to-text)

A small command-line tool that turns English speech into text on this Mac with
Apple's macOS 26 `SpeechAnalyzer` + `SpeechTranscriber`. This is the "Apple" side
of the Phase 5 STT A/B test (DECISIONS D-06); the Python core runs it as a
subprocess. No network, no telemetry. It never records from the microphone
(audio comes from a file or stdin) and never downloads a model.

- Binary: `app/SpeechCLI/build/timmy-stt` (arm64, hardened runtime, signed "Apple Development")
- Identifier: `io.github.mrpythoneer.timmy.stt`. `Info.plist` is embedded in `__TEXT,__info_plist` and holds
  `NSSpeechRecognitionUsageDescription` and `NSMicrophoneUsageDescription`.
- Needs macOS 26.0+ and an installed English speech model (see `check`).

## Build

```sh
app/SpeechCLI/build.sh
```

This runs `swift build -c release --arch arm64` (scratch dir `build/.swiftpm`), copies
the binary to `build/timmy-stt`, and signs it the same way `app/Bridge/build.sh` does
(SHA-1 of the first "Apple Development" identity, or `TIMMY_SIGN_IDENTITY`).

## Commands

```sh
timmy-stt check [--locale en-US]
timmy-stt file <path> [--json] [--locale en-US]
timmy-stt stream [--rate 16000] [--chunk-ms 100] [--fast] [--locale en-US]
```

| Command | Output (stdout, JSON, one object per line) |
|---|---|
| `check` | `ok, locale, transcriber_available, locale_supported, asset_status, in_installed_locales, installed_locales, reserved_locales, max_reserved_locales, analyzer_format, sfspeech_authorization`, plus `message` when not ok. Exits 3 when the model is missing. |
| `file <path> --json` | `{"text", "elapsed_s", "prepare_s", "audio_s", "engine": "apple", "locale"}`. Without `--json` it prints only the text. |
| `stream` | `{"partial", "t"}` each time the partial text changes, then at stdin EOF `{"text", "finalize_s", "audio_s", "engine", "locale"}` |

- `file` takes any file AVAudioFile can read (WAV/AIFF/CAF, any sample rate). It reads 1 s
  chunks and converts them with AVAudioConverter.
- `elapsed_s` runs from the first buffer fed to the last final result. `prepare_s` is
  `prepareToAnalyze` + `start` (attaching the model).
- `stream` reads raw little-endian Int16 mono PCM at `--rate` from stdin, as it arrives
  (`--chunk-ms` sets the read size, default 100 ms).
  - A partial is the finalized text so far plus the current volatile text. `t` is
    seconds since the tool started.
  - `finalize_s` runs from reading EOF on stdin to the final text being ready.
  - `--fast` adds the `fastResults` reporting option.
- stderr gets one line `timmy-stt: ready in X s, analyzer format …` once the analyzer
  can take audio, plus any error text.
- Errors print `{"error": "...", "engine": "apple"}` on stdout.
- Exit codes: 0 ok, 1 runtime error, 2 usage, 3 model asset missing or locale not supported.

## Permissions (measured 2026-12-21, macOS 26.7.3)

- **No authorization is needed.**
  - `SpeechAnalyzer`/`SpeechTranscriber` transcribed files with no prompt, even from an
    unsigned scratch binary that had no Info.plist.
  - `SFSpeechRecognizer.authorizationStatus()` stays `notDetermined` throughout. The new
    API doesn't consult it; `check` reports it only for the record.
- The embedded Info.plist (usage strings and bundle id) is there so the binary has a
  stable identity if a later macOS starts asking.
- The microphone is not this tool's business: the Timmy app owns the mic and pipes PCM in.

## Model asset quirk

`AssetInventory.status(forModules:)` returns `.supported` (not `.installed`) for en-US
as long as this client hasn't reserved the locale (`AssetInventory.reservedLocales` is
empty). Even so:
- `SpeechTranscriber.installedLocales` lists en-US.
- Analysis works at once with no download (a 2 s clip took about 0.5 s end to end,
  process start included).

The model is already on disk: system Dictation / Apple Intelligence installed it. So
`timmy-stt` treats the model as usable when either signal says so: `status == .installed`,
or the locale is in `installedLocales`. If neither holds, it prints a message and exits 3.

`timmy-stt` never calls `AssetInventory.reserve(locale:)`, `assetInstallationRequest`,
or `downloadAndInstall()`. The user has to approve any download, for example by turning
on Dictation for that language in System Settings › Keyboard.

## The glue (no macOS 27 helpers)

`CaptureInputSequenceProvider` / `AnalyzerInputConverter` need macOS 27 (D-06). On
macOS 26, `Session.swift` does the same job itself, in these steps:

1. Build `SpeechTranscriber(locale:transcriptionOptions:reportingOptions:attributeOptions:)`.
   - `file` uses no reporting options (finals only).
   - `stream` uses `[.volatileResults]`, or `[.volatileResults, .fastResults]` with `--fast`.
2. Get the format from `SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith:)`. Here it
   is **Int16, 16 kHz, 1 ch, interleaved**.
3. Create the analyzer: `SpeechAnalyzer(modules:options:)` with
   `Options(priority: .userInitiated, modelRetention: .lingering)`.
4. Start the analyzer: `prepareToAnalyze(in:)`, then `start(inputSequence:)` on an
   `AsyncStream<AnalyzerInput>`.
5. Feed audio. Each incoming `AVAudioPCMBuffer`, in any PCM format, goes through one
   long-lived `AVAudioConverter`:
   - `primeMethod = .none`, so the converter adds no leading silence.
   - Input is supplied with `.haveData` once, then `.noDataNow`, so there are no seams
     between chunks.
   - At the end it gets `.endOfStream` to flush.
   - Pass-through when the formats already match.
   - Each converted buffer is wrapped in `AnalyzerInput(buffer:)` and yielded.
6. Read results with `for try await r in transcriber.results`.
   - `r.isFinal` → append `String(r.text.characters)` to the final text.
   - Otherwise it is the current volatile text.
7. At the end: `continuation.finish()`, then `finalizeAndFinishThroughEndOfInput()`, then
   wait for the results loop to end.

## SDK signatures relied on

These are from `MacOSX26.5.sdk/System/Library/Frameworks/Speech.framework/Versions/A/Modules/Speech.swiftmodule/arm64e-apple-macos.swiftinterface`
(Xcode 26.6, Swift 6.3), copied verbatim:

```swift
final public actor SpeechAnalyzer : Swift.Sendable {
  public convenience init(modules: [any Speech.SpeechModule], options: Speech.SpeechAnalyzer.Options? = nil)
  final public func prepareToAnalyze(in audioFormat: AVFAudio.AVAudioFormat?) async throws
  final public func start<InputSequence>(inputSequence: InputSequence) async throws where InputSequence : Swift.Sendable, InputSequence : _Concurrency.AsyncSequence, InputSequence.Element == Speech.AnalyzerInput
  final public func finalizeAndFinishThroughEndOfInput() async throws
  public static func bestAvailableAudioFormat(compatibleWith modules: [any Speech.SpeechModule]) async -> AVFAudio.AVAudioFormat?
}
extension Speech.SpeechAnalyzer {
  public struct Options : Swift.Sendable, Swift.Equatable {
    public enum ModelRetention { case whileInUse, lingering, processLifetime }
    public init(priority: _Concurrency.TaskPriority, modelRetention: Speech.SpeechAnalyzer.Options.ModelRetention)
  }
}
public struct AnalyzerInput : @unchecked Swift.Sendable {
  public init(buffer: AVFAudio.AVAudioPCMBuffer)
}
final public class SpeechTranscriber : Speech.SpeechModule, Speech.LocaleDependentSpeechModule {
  convenience public init(locale: Foundation.Locale, preset: Speech.SpeechTranscriber.Preset)          // check only (.transcription)
  convenience public init(locale: Foundation.Locale, transcriptionOptions: Swift.Set<Speech.SpeechTranscriber.TranscriptionOption>, reportingOptions: Swift.Set<Speech.SpeechTranscriber.ReportingOption>, attributeOptions: Swift.Set<Speech.SpeechTranscriber.ResultAttributeOption>)
  public enum ReportingOption { case volatileResults, alternativeTranscriptions, fastResults }
  public static var isAvailable: Swift.Bool { get }
  public static func supportedLocale(equivalentTo locale: Foundation.Locale) async -> Foundation.Locale?
  public static var installedLocales: [Foundation.Locale] { get async }
  final public var results: some Swift.Sendable & _Concurrency.AsyncSequence<Speech.SpeechTranscriber.Result, any Swift.Error> { get }
  public struct Result : Speech.SpeechModuleResult, ... {
    public let range: CoreMedia.CMTimeRange
    public let resultsFinalizationTime: CoreMedia.CMTime
    public var text: Foundation.AttributedString { get }
  }
}
extension Speech.SpeechModuleResult { public var isFinal: Swift.Bool { get } }
final public class AssetInventory {
  public static var maximumReservedLocales: Swift.Int { get }
  public static var reservedLocales: [Foundation.Locale] { get async }
  public enum Status : Swift.Comparable { case unsupported, supported, downloading, installed }
  public static func status(forModules modules: [any Speech.SpeechModule]) async -> Speech.AssetInventory.Status
}
```

The tool also calls `SFSpeechRecognizer.authorizationStatus()` (old API, reported only)
and, from AVFAudio, `AVAudioConverter.convert(to:error:withInputFrom:)` and
`AVAudioFile.read(into:frameCount:)`.

## Benchmark

```sh
eval/voice/make_clips.sh                       # 66 synthetic `say` clips -> ~/timmy-sandbox/voice-clips/
python3 app/SpeechCLI/bench/bench_apple.py     # -> docs/measurements/2026-12-21-stt-apple.json
```

`bench_apple.py` uses only the standard library. It does three passes:
- `file` mode.
- `stream` mode at real-time pace: 100 ms chunks, stdin closed one chunk after the last
  write.
- The same stream pass with `--fast`.

For each clip it records the text, WER, `elapsed_s`, `finalize_s` (inside the tool) and
`finalize_wall_s` (seen by the caller). The summary is at the top of the JSON.
`--rescore` recomputes WER and the summary of an existing result file without running
the passes again.

### Results 2026-12-21

Run on an M4 Air, macOS 26.7.3: 66 clips (22 phrases × Samantha / Daniel / Eddy),
1.3–4.3 s of audio. Full data in `docs/measurements/2026-12-21-stt-apple.json`.

| Pass | Latency (median / p90 / max) | Mean WER | Exact |
|---|---|---|---|
| `file` | elapsed 0.063 / 0.115 / 0.221 s; process wall 0.20 / 0.38 s | 2.2 % | 57/66 |
| `stream` | **finalize 0.059 / 0.105 / 0.208 s** after end of speech | 2.2 % | 57/66 |
| `stream --fast` | finalize 0.046 / 0.085 / 0.24 s | 4.5 % | 53/66 |

- **Finalize latency** is about 60 ms after end of speech, far under the 1 s target.
- **Startup:** from process spawn to analyzer ready takes about 0.13 s (median).
- **Partials:**
  - With volatile results alone, short clips get almost no partial before EOF (1 of 66).
    On a 10.8 s sentence the first partial came at 3.9 s.
  - `--fast` brings the first partial to about 1.0 s, but it also degrades the finals
    (WER doubles). So use `--fast` only if live captions matter more than accuracy.
- **Errors:** mostly from the robotic Eddy voice. Real confusions were "IB" dropped or
  heard as "B", en-GB "Mum", and "desk"/"disk".
- **Times come out without a colon:** Apple writes spoken times as "at 930" and "7.15".
  The tool layer must parse these.

## Layout

```
Package.swift            SwiftPM, one executable target timmy-stt (Swift 5 language mode), links Speech/AVFoundation/CoreMedia,
                         embeds Info.plist via -sectcreate __TEXT __info_plist
Info.plist               bundle id + usage strings (embedded, not a bundle)
Sources/timmy-stt/       TimmySTT.swift (CLI: check/file/stream, JSON out), Session.swift (analyzer glue, Resampler)
bench/bench_apple.py     A/B benchmark + WER scorer for the Apple side
build.sh                 build + sign + verify
```
