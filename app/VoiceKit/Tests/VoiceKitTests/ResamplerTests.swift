import AVFoundation
import XCTest
@testable import VoiceKit

final class ResamplerTests: XCTestCase {
    func testCapacityMath() {
        XCTAssertEqual(Resampler.capacity(inFrames: 4800, sourceRate: 48000, targetRate: 16000), 1600 + 1024)
        XCTAssertEqual(Resampler.capacity(inFrames: 4410, sourceRate: 44100, targetRate: 16000), 1600 + 1024)
        XCTAssertEqual(Resampler.capacity(inFrames: 1024, sourceRate: 48000, targetRate: 16000), 342 + 1024)   // 341.33 rounds up
        XCTAssertEqual(Resampler.capacity(inFrames: 1, sourceRate: 44100, targetRate: 16000), 1 + 1024)
        XCTAssertEqual(Resampler.capacity(inFrames: 0, sourceRate: 48000, targetRate: 16000), 1024)
    }

    /// Streams `seconds` of a 440 Hz sine at `rate` with `channels` in `chunk`-frame pieces; returns the
    /// 16 kHz mono output.
    func stream(rate: Double, channels: AVAudioChannelCount, chunk: Int, seconds: Double = 1.0) throws -> [Float] {
        let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: channels, interleaved: false)!
        let r = try Resampler(from: fmt, to: Resampler.speechFormat)
        let total = Int(rate * seconds)
        var out: [Float] = []
        func take(_ b: AVAudioPCMBuffer?) {
            guard let b, b.frameLength > 0 else { return }
            out.append(contentsOf: UnsafeBufferPointer(start: b.floatChannelData![0], count: Int(b.frameLength)))
        }
        var i = 0
        while i < total {
            let n = min(chunk, total - i)
            let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(n))!
            b.frameLength = AVAudioFrameCount(n)
            for c in 0..<Int(channels) {
                for k in 0..<n { b.floatChannelData![c][k] = 0.5 * Float(sin(2 * .pi * 440 * Double(i + k) / rate)) }
            }
            take(try r.convert(b))
            i += n
        }
        take(try r.flush())
        return out
    }

    func testStreamedLengthIs16kPerSecond() throws {
        for (rate, ch, chunk) in [(48000.0, AVAudioChannelCount(1), 1024), (48000, 2, 4800), (44100, 1, 441), (44100, 2, 1000), (24000, 1, 480), (48000, 1, 4800), (48000, 1, 17)] {
            let out = try stream(rate: rate, channels: ch, chunk: chunk)
            XCTAssertEqual(Double(out.count), 16000, accuracy: 1, "rate \(rate) ch \(ch) chunk \(chunk)")
        }
    }

    func testLevelSurvivesConversionAndDownmix() throws {
        for ch in [AVAudioChannelCount(1), 2] {
            let out = try stream(rate: 48000, channels: ch, chunk: 1024)
            let mid = out[2000..<14000]                   // skip the filter edges
            XCTAssertEqual(Endpointer.energy(mid), 0.5 / 2.0.squareRoot(), accuracy: 0.02, "channels \(ch)")
        }
    }

    func testPassThroughWhenFormatsMatch() throws {
        let r = try Resampler(from: Resampler.speechFormat, to: Resampler.speechFormat)
        let b = AVAudioPCMBuffer(pcmFormat: Resampler.speechFormat, frameCapacity: 320)!
        b.frameLength = 320
        XCTAssertTrue(try r.convert(b) === b)
        XCTAssertNil(try r.flush())
    }
}
