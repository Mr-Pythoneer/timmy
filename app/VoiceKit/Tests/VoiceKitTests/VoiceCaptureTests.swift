import AVFoundation
import Speech
import XCTest
@testable import VoiceKit

/// End-to-end over `AudioSource.file` only: these tests never open the microphone.
/// They need macOS 26 and the en-US speech model; they skip otherwise.
@available(macOS 26.0, *)
final class VoiceCaptureTests: XCTestCase {
    static let clips = URL(fileURLWithPath: NSString(string: "~/timmy-sandbox/voice-clips").expandingTildeInPath)

    override func setUpWithError() throws {
        try XCTSkipUnless(SpeechTranscriber.isAvailable, "SpeechTranscriber unavailable")
    }

    func clip(_ name: String) throws -> URL {
        let u = Self.clips.appendingPathComponent(name)
        try XCTSkipUnless(FileManager.default.fileExists(atPath: u.path), "no clip \(u.path) (eval/voice/make_clips.sh)")
        return u
    }

    /// A 16 kHz mono WAV in the scratch temp dir: lead noise + synthetic "speech" + nothing after.
    func synthWav(_ parts: [Signal.Part]) throws -> URL {
        let x = Signal.make(parts)
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("voicekit-\(UUID().uuidString).wav")
        let f = try AVAudioFile(forWriting: url, settings: [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 16000,
                                                            AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16])
        let b = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: AVAudioFrameCount(x.count))!
        b.frameLength = AVAudioFrameCount(x.count)
        for (i, v) in x.enumerated() { b.floatChannelData![0][i] = v }
        try f.write(from: b)
        addTeardownBlock { try? FileManager.default.removeItem(at: url) }
        return url
    }

    struct Observed {
        var ends: [VoiceResult] = []
        var partials: [String] = []
        var levels: [Float] = []
        var callbacksAfterEnd = 0
        var offMain = 0
    }

    /// Runs one capture, optionally acting after `after` seconds, and waits `linger` s after onEnd for strays.
    func observe(_ cap: VoiceCapture, _ url: URL, after: Double? = nil, act: ((VoiceCapture) -> Void)? = nil,
                 timeout: Double = 20, linger: Double = 1.5) throws -> Observed {
        var o = Observed()
        let ended = expectation(description: "onEnd")
        cap.onPartial = { p in
            if !Thread.isMainThread { o.offMain += 1 }
            if !o.ends.isEmpty { o.callbacksAfterEnd += 1 }
            o.partials.append(p)
        }
        cap.onLevel = { l in
            if !Thread.isMainThread { o.offMain += 1 }
            if !o.ends.isEmpty { o.callbacksAfterEnd += 1 }
            o.levels.append(l)
        }
        cap.onEnd = { r in
            if !Thread.isMainThread { o.offMain += 1 }
            o.ends.append(r)
            if o.ends.count == 1 { ended.fulfill() }
        }
        try cap.start(source: .file(url))
        XCTAssertTrue(cap.isRunning)
        if let after, let act {
            DispatchQueue.main.asyncAfter(deadline: .now() + after) { act(cap) }
        }
        wait(for: [ended], timeout: timeout)
        let pause = expectation(description: "linger")
        DispatchQueue.main.asyncAfter(deadline: .now() + linger) { pause.fulfill() }
        wait(for: [pause], timeout: linger + 5)
        XCTAssertEqual(o.ends.count, 1, "onEnd must fire exactly once")
        XCTAssertEqual(o.callbacksAfterEnd, 0, "no callbacks after onEnd")
        XCTAssertEqual(o.offMain, 0, "callbacks on the main queue")
        XCTAssertFalse(cap.isRunning)
        return o
    }

    func testRealClipEndsAtEndpointWithText() throws {
        var c = VoiceCapture.Config()
        c.fileLeadInSeconds = 0.5
        let cap = VoiceCapture(config: c)
        let o = try observe(cap, try clip("c05_samantha.wav"))
        let r = o.ends[0]
        XCTAssertEqual(r.reason, .endpoint)
        XCTAssertEqual(r.text.lowercased().trimmingCharacters(in: .punctuationCharacters), "check my email")
        XCTAssertGreaterThan(r.audioSeconds, 1.5)
        XCTAssertLessThan(r.finalizeSeconds, 1.0)
        XCTAssertFalse(o.partials.isEmpty)
        XCTAssertEqual(o.levels.last, 0)                         // level drops to 0 when capture stops
        XCTAssertTrue(o.levels.contains { $0 > 0.5 })            // speech is loud on the meter
        let d = try XCTUnwrap(cap.lastDiagnostics)
        XCTAssertNotNil(d.speechStart)
        XCTAssertEqual(try XCTUnwrap(d.captureEnd) - XCTUnwrap(d.sourceEnd), 0.7, accuracy: 0.25)   // ~silenceMs after the clip
    }

    func testTimesAreFixed() throws {
        // c03: "schedule a meeting at nine thirty tomorrow" — Apple writes "at 930".
        var c = VoiceCapture.Config()
        c.fileLeadInSeconds = 0.5
        let o = try observe(VoiceCapture(config: c), try clip("c03_samantha.wav"))
        XCTAssertTrue(o.ends[0].text.contains("9:30"), o.ends[0].text)
    }

    func testSpeechFromSampleZeroStillTranscribed() throws {
        // No lead-in: the endpointer's floor is seeded by speech, so its start detection is late or
        // missing (see EndpointerTests). Every frame still reaches the analyzer, so no word is lost.
        let o = try observe(VoiceCapture(), try clip("c05_samantha.wav"))
        XCTAssertTrue([.finished, .endpoint].contains(o.ends[0].reason))
        XCTAssertEqual(o.ends[0].text.lowercased().trimmingCharacters(in: .punctuationCharacters), "check my email")
    }

    func testCancelDiscardsAndAllowsRestart() throws {
        var c = VoiceCapture.Config()
        c.fileLeadInSeconds = 0.5
        let cap = VoiceCapture(config: c)
        let url = try clip("c05_samantha.wav")
        let o = try observe(cap, url, after: 0.9, act: { $0.cancel() })
        XCTAssertEqual(o.ends[0].reason, .cancelled)
        XCTAssertEqual(o.ends[0].text, "")
        XCTAssertEqual(o.ends[0].audioSeconds, 0.9, accuracy: 0.3)
        // The same object can run again.
        let o2 = try observe(cap, url)
        XCTAssertEqual(o2.ends[0].reason, .endpoint)
    }

    func testFinishStopsAndFinalizes() throws {
        // Continuous synthetic tone: no endpoint, so finish() decides.
        let url = try synthWav([.noise(0.5, 0.004), .speech(6.0, 0.2)])
        let o = try observe(VoiceCapture(), url, after: 2.0, act: { $0.finish() })
        XCTAssertEqual(o.ends[0].reason, .finished)
        XCTAssertEqual(o.ends[0].audioSeconds, 2.0, accuracy: 0.3)
        XCTAssertLessThan(o.ends[0].finalizeSeconds, 1.5)
    }

    func testMaxLength() throws {
        var c = VoiceCapture.Config()
        c.maxSeconds = 2.0
        let url = try synthWav([.noise(0.5, 0.004), .speech(4.0, 0.2)])
        let o = try observe(VoiceCapture(config: c), url)
        XCTAssertEqual(o.ends[0].reason, .maxLength)
        XCTAssertEqual(o.ends[0].audioSeconds, 2.0, accuracy: 0.05)
    }

    func testFinishAndCancelAfterEndAreNoOps() throws {
        var c = VoiceCapture.Config()
        c.fileLeadInSeconds = 0.5
        let cap = VoiceCapture(config: c)
        let o = try observe(cap, try clip("c05_samantha.wav"))
        cap.finish()
        cap.cancel()
        let pause = expectation(description: "pause")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { pause.fulfill() }
        wait(for: [pause], timeout: 3)
        XCTAssertEqual(o.ends.count, 1)
    }

    func testStartErrors() throws {
        let cap = VoiceCapture()
        XCTAssertThrowsError(try cap.start(source: .file(URL(fileURLWithPath: "/nonexistent/x.wav")))) { e in
            guard case VoiceCaptureError.file = e else { return XCTFail("\(e)") }
        }
        XCTAssertFalse(cap.isRunning)
        let url = try synthWav([.noise(0.3, 0.004), .speech(1.0, 0.2)])
        let ended = expectation(description: "end")
        cap.onEnd = { _ in ended.fulfill() }
        try cap.start(source: .file(url))
        XCTAssertThrowsError(try cap.start(source: .file(url))) { e in
            XCTAssertEqual(e as? VoiceCaptureError, .busy)
        }
        cap.cancel()
        wait(for: [ended], timeout: 5)
    }
}
