import AVFoundation
import CoreMedia
import Foundation
import Speech

/// One SpeechAnalyzer + SpeechTranscriber run fed from an AsyncStream<AnalyzerInput>.
///
/// The macOS 27 helpers (CaptureInputSequenceProvider, AnalyzerInputConverter) don't
/// exist on macOS 26, so this is the glue: callers push AVAudioPCMBuffers in any
/// PCM format, `Resampler` converts them to `bestAvailableAudioFormat`, and each
/// converted buffer is wrapped in `AnalyzerInput` and yielded to the stream.
final class Session: @unchecked Sendable {
    let locale: Locale
    let transcriber: SpeechTranscriber
    let analyzer: SpeechAnalyzer
    let analyzerFormat: AVAudioFormat
    private let input: AsyncStream<AnalyzerInput>
    private let continuation: AsyncStream<AnalyzerInput>.Continuation
    private var resultsTask: Task<Void, Error>?
    private var resampler: Resampler?

    private let lock = NSLock()
    private var finalized: String = ""      // concatenated final results
    private var volatile: String = ""       // latest volatile (not yet final) text
    private var lastPartial: String = ""
    private(set) var framesIn: AVAudioFramePosition = 0
    private(set) var lastFinalAt: Date?

    /// Called (on the results task) whenever finalized+volatile text changes.
    var onPartial: ((String) -> Void)?

    private init(locale: Locale, transcriber: SpeechTranscriber, analyzer: SpeechAnalyzer,
                 format: AVAudioFormat) {
        self.locale = locale
        self.transcriber = transcriber
        self.analyzer = analyzer
        self.analyzerFormat = format
        (input, continuation) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .unbounded)
    }

    /// Builds the transcriber and analyzer, refusing (exit code 3 path) when the
    /// locale's model asset is not installed. Never downloads anything.
    static func make(localeID: String, reporting: Set<SpeechTranscriber.ReportingOption>) async throws -> Session {
        guard SpeechTranscriber.isAvailable else { throw CLIError.unavailable("SpeechTranscriber.isAvailable is false on this device") }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: localeID)) else {
            throw CLIError.unsupported(localeID)
        }
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                                            reportingOptions: reporting, attributeOptions: [])
        let asset = await assetState(transcriber, locale: locale)
        guard asset.usable else { throw CLIError.assetMissing(locale.identifier(.bcp47), asset.status) }
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            throw CLIError.unavailable("bestAvailableAudioFormat returned nil")
        }
        let analyzer = SpeechAnalyzer(modules: [transcriber],
                                      options: SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .lingering))
        return Session(locale: locale, transcriber: transcriber, analyzer: analyzer, format: format)
    }

    /// Loads the model and starts the analyzer on the input stream. Returns once
    /// the analyzer is ready to take audio.
    func start() async throws {
        resultsTask = Task { [weak self] in
            guard let self else { return }
            for try await result in self.transcriber.results {
                let text = String(result.text.characters)
                let (partial, changed) = self.lock.withLock { () -> (String, Bool) in
                    if result.isFinal {
                        self.finalized = Session.join(self.finalized, text)
                        self.volatile = ""
                        self.lastFinalAt = Date()
                    } else {
                        self.volatile = text
                    }
                    let partial = Session.join(self.finalized, self.volatile)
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
        framesIn += AVAudioFramePosition(buffer.frameLength)
        if let out = try resampler!.convert(buffer), out.frameLength > 0 {
            continuation.yield(AnalyzerInput(buffer: out))
        }
    }

    /// End of audio: flush the resampler, close the stream, finalize everything
    /// and wait until the last final result has been delivered.
    func finish() async throws -> String {
        if let tail = try resampler?.flush(), tail.frameLength > 0 {
            continuation.yield(AnalyzerInput(buffer: tail))
        }
        continuation.finish()
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        try await resultsTask?.value
        return lock.withLock { Session.join(finalized, volatile) }
    }

    static func join(_ a: String, _ b: String) -> String {
        if a.isEmpty { return b.trimmingCharacters(in: .whitespaces) }
        if b.isEmpty { return a }
        if a.last!.isWhitespace || b.first!.isWhitespace { return (a + b).trimmingCharacters(in: .whitespaces) }
        return a + " " + b
    }

    /// Whether the model for `locale` is on this Mac. Measured 2026-12-21 (macOS 26.7.3):
    /// `AssetInventory.status` says `.supported` for en-US until *this app* reserves the
    /// locale, yet the model is already on disk (system Dictation / Apple Intelligence
    /// installed it), `SpeechTranscriber.installedLocales` lists en-US and analysis works
    /// with no download. So either signal counts; neither means "missing, exit 3".
    static func assetState(_ t: SpeechTranscriber, locale: Locale) async -> (usable: Bool, status: String, inInstalledLocales: Bool) {
        let status = await AssetInventory.status(forModules: [t])
        let id = locale.identifier(.bcp47)
        let listed = await SpeechTranscriber.installedLocales.contains { $0.identifier(.bcp47) == id }
        return (status == .installed || listed, statusName(status), listed)
    }

    static func statusName(_ s: AssetInventory.Status) -> String {
        switch s {
        case .unsupported: return "unsupported"
        case .supported: return "supported"
        case .downloading: return "downloading"
        case .installed: return "installed"
        @unknown default: return "unknown"
        }
    }
}

/// AVAudioConverter wrapper that keeps converter state across chunks, so
/// sample-rate conversion of a live stream has no seams. Pass-through when the
/// formats already match.
final class Resampler {
    let source: AVAudioFormat
    let target: AVAudioFormat
    private let converter: AVAudioConverter?
    private var pending: AVAudioPCMBuffer?
    private var ended = false

    init(from source: AVAudioFormat, to target: AVAudioFormat) throws {
        self.source = source
        self.target = target
        if source.isEqual(target) {
            converter = nil
        } else {
            guard let c = AVAudioConverter(from: source, to: target) else {
                throw CLIError.audio("no AVAudioConverter from \(source) to \(target)")
            }
            c.primeMethod = .none   // no leading silence; we feed one continuous stream
            converter = c
        }
    }

    func convert(_ buffer: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer? {
        guard let converter else { return buffer }
        pending = buffer
        return try drain(converter, endAfterPending: false)
    }

    func flush() throws -> AVAudioPCMBuffer? {
        guard let converter, !ended else { return nil }
        ended = true
        return try drain(converter, endAfterPending: true)
    }

    private func drain(_ converter: AVAudioConverter, endAfterPending: Bool) throws -> AVAudioPCMBuffer? {
        let inFrames = Double(pending?.frameLength ?? 0)
        let ratio = target.sampleRate / source.sampleRate
        let capacity = AVAudioFrameCount((inFrames * ratio).rounded(.up)) + 1024
        guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else {
            throw CLIError.audio("could not allocate output buffer")
        }
        var err: NSError?
        let status = converter.convert(to: out, error: &err) { _, inStatus in
            if let buf = self.pending {
                self.pending = nil
                inStatus.pointee = .haveData
                return buf
            }
            inStatus.pointee = endAfterPending ? .endOfStream : .noDataNow
            return nil
        }
        if status == .error { throw CLIError.audio("AVAudioConverter: \(err?.localizedDescription ?? "error")") }
        return out
    }
}

enum CLIError: Error, CustomStringConvertible {
    case usage(String)
    case unsupported(String)
    case unavailable(String)
    case assetMissing(String, String)
    case audio(String)

    var description: String {
        switch self {
        case .usage(let s): return s
        case .unsupported(let l): return "locale \(l) is not supported by SpeechTranscriber"
        case .unavailable(let s): return "speech transcription unavailable: \(s)"
        case .assetMissing(let l, let st):
            return "the on-device speech model for \(l) is not installed (status: \(st)). timmy-stt never downloads it; "
                + "approve the download yourself (e.g. turn on Dictation for this language in System Settings › Keyboard), then run `timmy-stt check` again"
        case .audio(let s): return s
        }
    }

    var exitCode: Int32 {
        switch self {
        case .usage: return 2
        case .assetMissing, .unsupported: return 3
        default: return 1
        }
    }
}
