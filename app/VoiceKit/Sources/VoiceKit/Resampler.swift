import AVFoundation

/// AVAudioConverter wrapper that keeps converter state across chunks, so sample-rate conversion of a
/// live stream has no seams. Pass-through when the formats already match. Multi-channel input is
/// down-mixed. From app/SpeechCLI/Sources/timmy-stt/Session.swift (`Resampler`).
///
/// Not thread-safe: use one instance from one thread (or serial queue) at a time.
public final class Resampler {
    public let source: AVAudioFormat
    public let target: AVAudioFormat
    private let converter: AVAudioConverter?
    private var pending: AVAudioPCMBuffer?
    private var ended = false

    /// 16 kHz mono Float32 (non-interleaved): the format VoiceKit's endpointer works in.
    public static let speechFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16000,
                                                   channels: 1, interleaved: false)!

    public init(from source: AVAudioFormat, to target: AVAudioFormat) throws {
        self.source = source
        self.target = target
        if source.isEqual(target) {
            converter = nil
        } else {
            guard let c = AVAudioConverter(from: source, to: target) else {
                throw VoiceCaptureError.audio("no AVAudioConverter from \(source) to \(target)")
            }
            // .normal: the converter compensates its own latency, so N input frames give exactly
            // N × ratio output frames over a stream, aligned with the input (measured: 1 s at 48 kHz ->
            // 16000 frames; with .none, which timmy-stt uses, the output is delayed and 16011 long).
            c.primeMethod = .normal
            if source.channelCount > target.channelCount { c.downmix = true }
            converter = c
        }
    }

    /// Output capacity for `inFrames` input frames: the exact rate ratio rounded up, plus 1024 frames of
    /// slack for what the converter held back from the previous chunk (its filter delay).
    public static func capacity(inFrames: Int, sourceRate: Double, targetRate: Double) -> AVAudioFrameCount {
        AVAudioFrameCount((Double(inFrames) * targetRate / sourceRate).rounded(.up)) + 1024
    }

    /// Converts one chunk. The output may be a little shorter than `in × ratio` (the converter keeps
    /// its filter tail until the next chunk or `flush()`).
    public func convert(_ buffer: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer? {
        guard let converter else { return buffer }
        pending = buffer
        return try drain(converter, endAfterPending: false)
    }

    /// End of stream: returns whatever the converter still holds.
    public func flush() throws -> AVAudioPCMBuffer? {
        guard let converter, !ended else { return nil }
        ended = true
        return try drain(converter, endAfterPending: true)
    }

    private func drain(_ converter: AVAudioConverter, endAfterPending: Bool) throws -> AVAudioPCMBuffer? {
        let inFrames = Int(pending?.frameLength ?? 0)
        let capacity = Resampler.capacity(inFrames: inFrames, sourceRate: source.sampleRate, targetRate: target.sampleRate)
        // AVAudioConverter works through input in ~4096-frame slices and sometimes returns a burst of
        // held-back output later (measured: 48 kHz in 4800-frame chunks -> 1365, 1365, …, 2731 out).
        // A single convert() into a fixed buffer would strand that burst, so keep pulling until the
        // converter reports it ran dry (or reached the end of the stream).
        var pieces: [AVAudioPCMBuffer] = []
        while true {
            guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else {
                throw VoiceCaptureError.audio("could not allocate output buffer")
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
            if status == .error { throw VoiceCaptureError.audio("AVAudioConverter: \(err?.localizedDescription ?? "error")") }
            if out.frameLength > 0 { pieces.append(out) }
            if status != .haveData || out.frameLength == 0 { break }   // .haveData = output full, more may follow
        }
        return Resampler.concat(pieces, format: target)
    }

    static func concat(_ pieces: [AVAudioPCMBuffer], format: AVAudioFormat) -> AVAudioPCMBuffer? {
        if pieces.count <= 1 { return pieces.first ?? AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1) }
        let total = pieces.reduce(0) { $0 + Int($1.frameLength) }
        guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(total)) else { return nil }
        let bytesPerFrame = Int(format.streamDescription.pointee.mBytesPerFrame)
        let outList = UnsafeMutableAudioBufferListPointer(out.mutableAudioBufferList)
        var offset = 0
        for p in pieces {
            let inList = UnsafeMutableAudioBufferListPointer(p.mutableAudioBufferList)
            let bytes = Int(p.frameLength) * bytesPerFrame
            for (o, i) in zip(outList, inList) {
                memcpy(o.mData! + offset, i.mData!, bytes)
            }
            offset += bytes
        }
        out.frameLength = AVAudioFrameCount(total)
        return out
    }
}
