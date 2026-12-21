import AVFoundation
import CoreMedia
import Foundation
import Speech

/// One SpeechAnalyzer + SpeechTranscriber run fed from an AsyncStream<AnalyzerInput>.
/// Ported from app/SpeechCLI/Sources/timmy-stt/Session.swift (the macOS 26 glue: the macOS 27 helpers
/// CaptureInputSequenceProvider / AnalyzerInputConverter don't exist yet). Callers push
/// AVAudioPCMBuffers in any PCM format; `Resampler` converts them to `bestAvailableAudioFormat`
/// (Int16 16 kHz mono here) and each converted buffer is yielded as an `AnalyzerInput`.
@available(macOS 26.0, *)
final class AnalyzerSession: @unchecked Sendable {
    let locale: Locale
    let transcriber: SpeechTranscriber
    let analyzer: SpeechAnalyzer
    let analyzerFormat: AVAudioFormat
    private let input: AsyncStream<AnalyzerInput>
    private let continuation: AsyncStream<AnalyzerInput>.Continuation
    private var resultsTask: Task<Void, Error>?
    private var resampler: Resampler?    // touched only by feed()/finish(), which the caller serializes

    private let lock = NSLock()
    private var finalized = ""     // concatenated final results
    private var volatile = ""      // latest volatile (not yet final) text
    private var lastPartial = ""

    /// Called on the results task whenever finalized+volatile text changes.
    var onPartial: ((String) -> Void)?

    private init(locale: Locale, transcriber: SpeechTranscriber, analyzer: SpeechAnalyzer, format: AVAudioFormat) {
        self.locale = locale
        self.transcriber = transcriber
        self.analyzer = analyzer
        self.analyzerFormat = format
        (input, continuation) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .unbounded)
    }

    /// Builds the transcriber and analyzer. Never downloads a model: refuses when the locale's asset is
    /// not installed (see app/SpeechCLI/README.md "Model asset quirk").
    static func make(localeID: String, reporting: Set<SpeechTranscriber.ReportingOption>) async throws -> AnalyzerSession {
        guard SpeechTranscriber.isAvailable else { throw VoiceCaptureError.unavailable("SpeechTranscriber.isAvailable is false on this device") }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: localeID)) else {
            throw VoiceCaptureError.unavailable("locale \(localeID) is not supported by SpeechTranscriber")
        }
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                                            reportingOptions: reporting, attributeOptions: [])
        let status = await AssetInventory.status(forModules: [transcriber])
        let id = locale.identifier(.bcp47)
        let listed = await SpeechTranscriber.installedLocales.contains { $0.identifier(.bcp47) == id }
        guard status == .installed || listed else {
            throw VoiceCaptureError.unavailable("the on-device speech model for \(id) is not installed; turn on Dictation for this language in System Settings › Keyboard")
        }
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            throw VoiceCaptureError.unavailable("bestAvailableAudioFormat returned nil")
        }
        let analyzer = SpeechAnalyzer(modules: [transcriber],
                                      options: SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .lingering))
        return AnalyzerSession(locale: locale, transcriber: transcriber, analyzer: analyzer, format: format)
    }

    /// Loads the model and starts the analyzer on the input stream. Returns once it can take audio.
    func start() async throws {
        resultsTask = Task { [weak self] in
            guard let self else { return }
            for try await result in self.transcriber.results {
                let text = String(result.text.characters)
                let (partial, changed) = self.lock.withLock { () -> (String, Bool) in
                    if result.isFinal {
                        self.finalized = AnalyzerSession.join(self.finalized, text)
                        self.volatile = ""
                    } else {
                        self.volatile = text
                    }
                    let partial = AnalyzerSession.join(self.finalized, self.volatile)
                    let changed = partial != self.lastPartial
                    self.lastPartial = partial
                    return (partial, changed)
                }
                if changed { self.onPartial?(partial) }
            }
        }
        try await analyzer.prepareToAnalyze(in: analyzerFormat)
        try await analyzer.start(inputSequence: input)
    }

    /// Converts `buffer` (any PCM format) to the analyzer format and queues it.
    func feed(_ buffer: AVAudioPCMBuffer) throws {
        if resampler == nil || !resampler!.source.isEqual(buffer.format) {
            resampler = try Resampler(from: buffer.format, to: analyzerFormat)
        }
        if let out = try resampler!.convert(buffer), out.frameLength > 0 {
            continuation.yield(AnalyzerInput(buffer: out))
        }
    }

    /// End of audio: flush the resampler, close the stream, finalize everything and wait until the
    /// last final result has been delivered.
    func finish() async throws -> String {
        if let tail = try resampler?.flush(), tail.frameLength > 0 {
            continuation.yield(AnalyzerInput(buffer: tail))
        }
        continuation.finish()
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        try await resultsTask?.value
        return lock.withLock { AnalyzerSession.join(finalized, volatile) }
    }

    /// Discard: stop analysis now, deliver nothing more.
    func cancel() async {
        continuation.finish()
        await analyzer.cancelAndFinishNow()
        resultsTask?.cancel()
    }

    static func join(_ a: String, _ b: String) -> String {
        if a.isEmpty { return b.trimmingCharacters(in: .whitespaces) }
        if b.isEmpty { return a }
        if a.last!.isWhitespace || b.first!.isWhitespace { return (a + b).trimmingCharacters(in: .whitespaces) }
        return a + " " + b
    }
}
