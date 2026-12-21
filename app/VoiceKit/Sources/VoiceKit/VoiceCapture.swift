import AVFoundation
import Foundation
import Speech

// MARK: - Public types (docs/phase6-contracts.md §6)

/// Where the audio comes from. `.file` plays any AVAudioFile-readable file through the same pipeline at
/// real-time pace, then ~1.5 s of low noise so the endpointer can fire (tests; never opens the mic).
public enum AudioSource {
    case microphone
    case file(URL)
}

public struct VoiceResult {
    public enum Reason: Equatable {
        case endpoint, maxLength, finished, cancelled, error(String)
    }
    /// Final transcript after `fixTimes`. Empty when cancelled / nothing was said.
    public let text: String
    public let reason: Reason
    /// Seconds of 16 kHz audio captured before capture stopped.
    public let audioSeconds: Double
    /// Seconds from the end of capture to the final text (0 for cancelled / errors before finalizing).
    public let finalizeSeconds: Double

    public init(text: String, reason: Reason, audioSeconds: Double, finalizeSeconds: Double) {
        self.text = text
        self.reason = reason
        self.audioSeconds = audioSeconds
        self.finalizeSeconds = finalizeSeconds
    }
}

public enum MicPermission {
    /// Read-only; never prompts.
    public static func status() -> AVAuthorizationStatus { AVCaptureDevice.authorizationStatus(for: .audio) }
    /// Shows the system prompt if undetermined. `done` runs on the main queue.
    public static func request(_ done: @escaping (Bool) -> Void) {
        AVCaptureDevice.requestAccess(for: .audio) { ok in DispatchQueue.main.async { done(ok) } }
    }
}

public enum VoiceCaptureError: Error, CustomStringConvertible, Equatable {
    /// Microphone not authorized (denied, restricted, or not asked yet: call `MicPermission.request` first).
    case micPermission(AVAuthorizationStatus)
    case noInput
    case busy
    case file(String)
    case audio(String)
    case engine(String)
    case unavailable(String)

    public var description: String {
        switch self {
        case .micPermission(let s):
            let name: String
            switch s {
            case .notDetermined: name = "not determined (call MicPermission.request first)"
            case .denied: name = "denied"
            case .restricted: name = "restricted"
            case .authorized: name = "authorized"
            @unknown default: name = "unknown"
            }
            return "microphone permission: \(name)"
        case .noInput: return "no audio input device"
        case .busy: return "a capture is already running"
        case .file(let s): return "audio file: \(s)"
        case .audio(let s): return s
        case .engine(let s): return "audio engine: \(s)"
        case .unavailable(let s): return "speech unavailable: \(s)"
        }
    }
}

// MARK: - VoiceCapture

@available(macOS 26.0, *)
public final class VoiceCapture {
    public struct Config {
        public var silenceMs = 700
        public var maxSeconds = 30.0
        public var preRollMs = 300
        public var locale = "en-US"
        /// `.file` only (additions to §6): seconds of low noise played before the file (a person's
        /// reaction time after pressing the key; 0 = file starts at once) and after it (lets the
        /// endpointer fire).
        public var fileLeadInSeconds = 0.0
        public var fileTailSeconds = 1.5
        public init() {}
    }

    /// Timing of the last finished run, for logs and benchmarks (an addition to §6; times in seconds).
    public struct Diagnostics {
        /// start() -> analyzer ready to take audio (model attach).
        public var analyzerReady: Double?
        /// Audio time at which the endpointer detected speech (nil: never).
        public var speechStart: Double?
        /// Number of distinct partials delivered, and when the first one came (since start()).
        public var partials = 0
        public var firstPartial: Double?
        /// `.file` only: since start(), when the last sample of the file itself (not the padding) was pushed.
        public var sourceEnd: Double?
        /// Since start(): when capture stopped, and when onEnd was delivered.
        public var captureEnd: Double?
        public var delivered: Double?
        /// `.file` only: file duration.
        public var fileSeconds: Double?
        public init() {}
    }

    public let config: Config
    public var onPartial: ((String) -> Void)?          // main queue
    public var onLevel: ((Float) -> Void)?             // 0…1, ~20 Hz, main queue
    public var onEnd: ((VoiceResult) -> Void)?         // main queue, exactly once per start()
    /// Set on the main queue just before `onEnd` fires.
    public private(set) var lastDiagnostics: Diagnostics?

    private var run: CaptureRun?

    public init(config: Config = .init()) {
        self.config = config
    }

    deinit { run?.abandon() }

    /// True from a successful start() until onEnd has been delivered.
    public var isRunning: Bool { run != nil }

    /// Starts capturing. Call on the main thread. Throws if a capture is running, the mic is not
    /// authorized / has no input, the file can't be read, or the engine won't start. Problems found
    /// later (e.g. the speech model is missing) arrive as `onEnd(.error)`.
    public func start(source: AudioSource = .microphone) throws {
        if run != nil { throw VoiceCaptureError.busy }
        guard SpeechTranscriber.isAvailable else { throw VoiceCaptureError.unavailable("SpeechTranscriber.isAvailable is false") }
        let r = CaptureRun(config: config, owner: self)
        try r.begin(source)
        run = r
    }

    /// The user pressed the key again: stop capture and finalize (reason `.finished`).
    /// No-op if the endpointer already ended the capture (that run still delivers its own onEnd).
    public func finish() { run?.finish() }

    /// Esc: stop, discard, `onEnd(.cancelled)` promptly. No-op if nothing is running.
    public func cancel() { run?.cancel() }

    // Called by the run on the main queue.
    fileprivate func deliverPartial(_ text: String, from r: CaptureRun) {
        guard run === r else { return }
        onPartial?(text)
    }
    fileprivate func deliverLevel(_ level: Float, from r: CaptureRun) {
        guard run === r else { return }
        onLevel?(level)
    }
    fileprivate func deliverEnd(_ result: VoiceResult, diagnostics: Diagnostics, from r: CaptureRun) {
        guard run === r else { return }
        run = nil
        lastDiagnostics = diagnostics
        onEnd?(result)
    }
}

// MARK: - One capture

/// One start() … onEnd. All mutable state lives on `q` (serial). Main-queue deliveries are all
/// enqueued from `q`, in order, so no partial or level can arrive after onEnd.
@available(macOS 26.0, *)
private final class CaptureRun: @unchecked Sendable {
    static let rate = 16000.0
    let config: VoiceCapture.Config
    weak var owner: VoiceCapture?
    let q = DispatchQueue(label: "VoiceKit.capture", qos: .userInitiated)
    let t0 = ProcessInfo.processInfo.systemUptime

    // q state
    var endpointer: Endpointer
    var residue: [Float] = []           // < 1 frame of 16 kHz samples
    var speechStarted = false
    var captureEnded = false
    var resultSent = false
    var reason: VoiceResult.Reason = .finished
    var samples = 0                     // 16 kHz samples taken in
    var captureEndedAt = 0.0
    var levelSumSq = 0.0
    var levelCount = 0
    var session: AnalyzerSession?
    var sessionError: Error?
    var pendingAudio: [AVAudioPCMBuffer] = []
    var finalizing = false
    var diag = VoiceCapture.Diagnostics()
    var lastPartial = ""

    // Source
    var engine: AVAudioEngine?
    var configObserver: NSObjectProtocol?
    var timer: DispatchSourceTimer?
    let stopLock = NSLock()
    var sourceStopped = false           // guarded by stopLock; read on the tap / feeder thread
    var ingestResampler: Resampler?     // source thread only

    init(config: VoiceCapture.Config, owner: VoiceCapture) {
        self.config = config
        self.owner = owner
        endpointer = Endpointer(rate: 16000, frameMs: 20, silenceMs: config.silenceMs, minSpeechMs: 200,
                                maxSeconds: config.maxSeconds, preRollMs: config.preRollMs)
    }

    func now() -> Double { ProcessInfo.processInfo.systemUptime - t0 }

    // MARK: begin

    func begin(_ source: AudioSource) throws {
        switch source {
        case .microphone: try beginMic()
        case .file(let url): try beginFile(url)
        }
        startAnalyzer()
    }

    private func beginMic() throws {
        let status = MicPermission.status()
        guard status == .authorized else { throw VoiceCaptureError.micPermission(status) }
        let engine = AVAudioEngine()
        let input = engine.inputNode
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.channelCount > 0, fmt.sampleRate > 0 else { throw VoiceCaptureError.noInput }
        input.installTap(onBus: 0, bufferSize: 1024, format: fmt) { [weak self] buf, _ in self?.ingest(buf) }
        engine.prepare()
        do {
            try engine.start()
        } catch {
            input.removeTap(onBus: 0)
            throw VoiceCaptureError.engine(error.localizedDescription)
        }
        self.engine = engine
        // A device change (AirPods connect, default input switched) stops the engine. Keep what was
        // heard and finalize, rather than hang until the user presses the key.
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil) { [weak self] _ in
            self?.q.async { self?.endCapture(.finished) }
        }
    }

    private func beginFile(_ url: URL) throws {
        let file: AVAudioFile
        do { file = try AVAudioFile(forReading: url) } catch { throw VoiceCaptureError.file(error.localizedDescription) }
        let fmt = file.processingFormat
        let total = AVAudioFrameCount(file.length)
        guard total > 0, let whole = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: total) else {
            throw VoiceCaptureError.file("empty or unreadable: \(url.path)")
        }
        do { try file.read(into: whole) } catch { throw VoiceCaptureError.file(error.localizedDescription) }
        let chunk = max(1, Int((fmt.sampleRate * 0.020).rounded()))          // 20 ms
        let fileFrames = Int(whole.frameLength)
        let leadChunks = Int((config.fileLeadInSeconds / 0.020).rounded())
        let fileChunks = (fileFrames + chunk - 1) / chunk
        let tailChunks = Int((config.fileTailSeconds / 0.020).rounded())
        let chunks = leadChunks + fileChunks + tailChunks
        diag.fileSeconds = Double(fileFrames) / fmt.sampleRate
        var noise = NoiseGenerator(seed: 0x5EED)

        let feeder = DispatchQueue(label: "VoiceKit.file", qos: .userInitiated)
        let timer = DispatchSource.makeTimerSource(flags: .strict, queue: feeder)
        var pushed = 0
        let tStart = ProcessInfo.processInfo.systemUptime
        timer.schedule(deadline: .now(), repeating: .milliseconds(20), leeway: .milliseconds(1))
        timer.setEventHandler { [weak self] in
            guard let self else { timer.cancel(); return }
            let due = min(chunks, Int((ProcessInfo.processInfo.systemUptime - tStart) / 0.020) + 1)
            while pushed < due {
                if self.isSourceStopped { return }
                let buf: AVAudioPCMBuffer
                let k = pushed - leadChunks
                if k >= 0 && k < fileChunks {
                    buf = Self.slice(whole, from: k * chunk, count: min(chunk, fileFrames - k * chunk))
                } else {
                    buf = Self.noiseBuffer(fmt, frames: chunk, gen: &noise)
                }
                self.ingest(buf)
                pushed += 1
                if pushed == leadChunks + fileChunks {
                    let t = self.now()
                    self.q.async { self.diag.sourceEnd = t }
                }
            }
            if pushed >= chunks {
                timer.cancel()
                self.q.async { self.endCapture(.finished) }   // source exhausted without an endpoint
            }
        }
        self.timer = timer
        timer.resume()
    }

    static func slice(_ src: AVAudioPCMBuffer, from start: Int, count: Int) -> AVAudioPCMBuffer {
        let out = AVAudioPCMBuffer(pcmFormat: src.format, frameCapacity: AVAudioFrameCount(count))!
        out.frameLength = AVAudioFrameCount(count)
        let ch = Int(src.format.channelCount)
        if let s = src.floatChannelData, let d = out.floatChannelData {
            let stride = src.format.isInterleaved ? ch : 1
            let chans = src.format.isInterleaved ? 1 : ch
            for c in 0..<chans { (d[c]).update(from: s[c] + start * stride, count: count * stride) }
        } else if let s = src.int16ChannelData, let d = out.int16ChannelData {
            let stride = src.format.isInterleaved ? ch : 1
            let chans = src.format.isInterleaved ? 1 : ch
            for c in 0..<chans { (d[c]).update(from: s[c] + start * stride, count: count * stride) }
        } else if let s = src.int32ChannelData, let d = out.int32ChannelData {
            let stride = src.format.isInterleaved ? ch : 1
            let chans = src.format.isInterleaved ? 1 : ch
            for c in 0..<chans { (d[c]).update(from: s[c] + start * stride, count: count * stride) }
        }
        return out
    }

    /// ~0.002 peak uniform noise (≈ −59 dBFS RMS): quiet for the endpointer, not digital silence.
    static func noiseBuffer(_ fmt: AVAudioFormat, frames: Int, gen: inout NoiseGenerator) -> AVAudioPCMBuffer {
        let out = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(frames))!
        out.frameLength = AVAudioFrameCount(frames)
        let n = frames * Int(fmt.channelCount)
        let chans = fmt.isInterleaved ? 1 : Int(fmt.channelCount)
        let per = fmt.isInterleaved ? n : frames
        if let d = out.floatChannelData {
            for c in 0..<chans { for i in 0..<per { d[c][i] = gen.next() * 0.002 } }
        } else if let d = out.int16ChannelData {
            for c in 0..<chans { for i in 0..<per { d[c][i] = Int16(gen.next() * 0.002 * 32767) } }
        } else if let d = out.int32ChannelData {
            for c in 0..<chans { for i in 0..<per { d[c][i] = Int32(Double(gen.next()) * 0.002 * 2147483647) } }
        }
        return out
    }

    private func startAnalyzer() {
        let locale = config.locale
        Task.detached(priority: .userInitiated) { [weak self] in
            do {
                let s = try await AnalyzerSession.make(localeID: locale, reporting: [.volatileResults])
                s.onPartial = { [weak self] text in self?.q.async { self?.partial(text) } }
                try await s.start()
                if let self {
                    self.q.async { self.sessionReady(s) }
                } else {
                    await s.cancel()
                }
            } catch {
                self?.q.async { self?.sessionFailed(error) }
            }
        }
    }

    // MARK: source thread

    var isSourceStopped: Bool { stopLock.withLock { sourceStopped } }

    /// Tap / feeder thread: any PCM format -> 16 kHz mono Float32 -> q.
    func ingest(_ buf: AVAudioPCMBuffer) {
        if isSourceStopped { return }
        do {
            if ingestResampler == nil || !ingestResampler!.source.isEqual(buf.format) {
                ingestResampler = try Resampler(from: buf.format, to: Resampler.speechFormat)
            }
            guard let out = try ingestResampler!.convert(buf), out.frameLength > 0 else { return }
            let copy = out === buf ? Self.slice(buf, from: 0, count: Int(buf.frameLength)) : out  // tap buffers are reused
            q.async { self.process(copy) }
        } catch {
            q.async { self.fail(error) }
        }
    }

    // MARK: q

    private func process(_ buf: AVAudioPCMBuffer) {
        guard !captureEnded, let p = buf.floatChannelData?[0] else { return }
        residue.append(contentsOf: UnsafeBufferPointer(start: p, count: Int(buf.frameLength)))
        let fs = endpointer.frameSize
        var toAnalyzer: [Float] = []
        var i = 0
        var event: Endpointer.Event?
        while residue.count - i >= fs {
            let frame = Array(residue[i..<(i + fs)])
            i += fs
            samples += fs
            for x in frame { levelSumSq += Double(x) * Double(x) }
            levelCount += fs
            if levelCount >= 800 { emitLevel() }                      // every 50 ms of audio
            let ev = endpointer.feed(frame)
            // Every frame goes to the analyzer, from the first one. The endpointer only decides when
            // to stop. (Gating the analyzer on the detected start + pre-roll lost the first word
            // whenever the floor was seeded by speech: "check my email" came out as "my email".)
            toAnalyzer.append(contentsOf: frame)
            if ev == .speech, !speechStarted {
                speechStarted = true
                diag.speechStart = Double(samples) / Self.rate
            }
            if ev == .end || ev == .max { event = ev; break }
        }
        residue.removeFirst(i)
        push(toAnalyzer)
        if let event { endCapture(event == .end ? .endpoint : .maxLength) }
    }

    private func emitLevel() {
        let rms = (levelSumSq / Double(max(1, levelCount))).squareRoot()
        levelSumSq = 0
        levelCount = 0
        let level = Self.level(rms: rms)
        DispatchQueue.main.async { [weak self] in
            guard let self, let o = self.owner else { return }
            o.deliverLevel(level, from: self)
        }
    }

    /// dBFS −60…0 -> 0…1.
    static func level(rms: Double) -> Float {
        guard rms > 0 else { return 0 }
        return Float(min(1, max(0, (20 * log10(rms) + 60) / 60)))
    }

    private func push(_ samples: [Float]) {
        guard !samples.isEmpty, sessionError == nil else { return }
        let buf = AVAudioPCMBuffer(pcmFormat: Resampler.speechFormat, frameCapacity: AVAudioFrameCount(samples.count))!
        buf.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { buf.floatChannelData![0].update(from: $0.baseAddress!, count: samples.count) }
        if let session {
            do { try session.feed(buf) } catch { fail(error) }
        } else {
            pendingAudio.append(buf)
        }
    }

    func endCapture(_ why: VoiceResult.Reason) {
        guard !captureEnded, !resultSent else { return }
        captureEnded = true
        captureEndedAt = now()
        diag.captureEnd = captureEndedAt
        reason = why
        stopSource()
        let tail = residue          // the last partial frame
        samples += residue.count
        residue.removeAll()
        push(tail)
        DispatchQueue.main.async { [weak self] in
            guard let self, let o = self.owner else { return }
            o.deliverLevel(0, from: self)
        }
        finalizeIfReady()
    }

    private func sessionReady(_ s: AnalyzerSession) {
        diag.analyzerReady = now()
        if resultSent { Task { await s.cancel() }; return }
        session = s
        let pending = pendingAudio
        pendingAudio.removeAll()
        for b in pending {
            do { try s.feed(b) } catch { fail(error); return }
        }
        finalizeIfReady()
    }

    private func sessionFailed(_ error: Error) {
        sessionError = error
        fail(error)
    }

    private func finalizeIfReady() {
        guard captureEnded, !resultSent, !finalizing, let s = session else { return }
        finalizing = true
        Task.detached(priority: .userInitiated) { [weak self] in
            do {
                let text = try await s.finish()
                self?.q.async { self?.complete(text) }
            } catch {
                self?.q.async { self?.fail(error) }
            }
        }
    }

    private func partial(_ text: String) {
        guard !resultSent else { return }
        let fixed = fixTimes(text)
        guard fixed != lastPartial else { return }
        lastPartial = fixed
        diag.partials += 1
        if diag.firstPartial == nil { diag.firstPartial = now() }
        DispatchQueue.main.async { [weak self] in
            guard let self, let o = self.owner else { return }
            o.deliverPartial(fixed, from: self)
        }
    }

    private func complete(_ text: String) {
        let fin = now() - captureEndedAt
        send(VoiceResult(text: fixTimes(text), reason: reason, audioSeconds: Double(samples) / Self.rate,
                         finalizeSeconds: fin))
    }

    func fail(_ error: Error) {
        guard !resultSent else { return }
        if !captureEnded {
            captureEnded = true
            captureEndedAt = now()
            diag.captureEnd = captureEndedAt
            stopSource()
        }
        if let s = session { Task { await s.cancel() } }
        send(VoiceResult(text: "", reason: .error(String(describing: error)),
                         audioSeconds: Double(samples) / Self.rate, finalizeSeconds: 0))
    }

    private func send(_ r: VoiceResult) {
        guard !resultSent else { return }
        resultSent = true
        diag.delivered = now()
        let d = diag
        DispatchQueue.main.async { [weak self] in
            guard let self, let o = self.owner else { return }
            o.deliverEnd(r, diagnostics: d, from: self)
        }
    }

    // MARK: control (any thread)

    func finish() { q.async { self.endCapture(.finished) } }

    func cancel() {
        q.async {
            guard !self.resultSent else { return }
            if !self.captureEnded {
                self.captureEnded = true
                self.captureEndedAt = self.now()
                self.diag.captureEnd = self.captureEndedAt
                self.stopSource()
            }
            if let s = self.session { Task { await s.cancel() } }
            self.send(VoiceResult(text: "", reason: .cancelled, audioSeconds: Double(self.samples) / Self.rate,
                                  finalizeSeconds: 0))
        }
    }

    /// Owner went away: close the mic synchronously, deliver nothing.
    func abandon() {
        q.sync {
            resultSent = true
            captureEnded = true
            stopSource()
            if let s = session { Task { await s.cancel() } }
        }
    }

    /// Stops the mic (removes the tap, stops the engine) or the file feeder. Idempotent.
    private func stopSource() {
        stopLock.withLock { sourceStopped = true }
        if let configObserver {
            NotificationCenter.default.removeObserver(configObserver)
            self.configObserver = nil
        }
        if let engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            self.engine = nil
        }
        timer?.cancel()
        timer = nil
    }
}

/// Deterministic uniform noise in −1…1 (xorshift), so file runs are repeatable.
struct NoiseGenerator {
    var state: UInt64
    init(seed: UInt64) { state = seed == 0 ? 0x9E3779B97F4A7C15 : seed }
    mutating func next() -> Float {
        state ^= state << 13
        state ^= state >> 7
        state ^= state << 17
        return Float(Double(state >> 11) / Double(1 << 53) * 2 - 1)
    }
}
