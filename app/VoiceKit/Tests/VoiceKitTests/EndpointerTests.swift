import XCTest
@testable import VoiceKit

/// Deterministic test signals. `Scenario.expected` values were produced by running the Python
/// `timmy_core.voice.stt.Endpointer` on the exact same samples (generator duplicated in Python, 2026-12-21),
/// so these tests pin the Swift port to the Python behaviour.
enum Signal {
    enum Part { case noise(Double, Float), speech(Double, Float) }   // seconds, amplitude

    static func make(_ parts: [Part], seed: UInt64 = 12345) -> [Float] {
        var st = seed
        var out: [Float] = []
        for p in parts {
            let (secs, amp, speech): (Double, Float, Bool)
            switch p {
            case .noise(let s, let a): (secs, amp, speech) = (s, a, false)
            case .speech(let s, let a): (secs, amp, speech) = (s, a, true)
            }
            let n = Int((secs * 16000).rounded())
            for i in 0..<n {
                st = st &* 6364136223846793005 &+ 1442695040888963407
                let u = Double(st >> 11) / 9007199254740992.0 * 2 - 1
                if speech {
                    let t = Double(i) / 16000
                    let x = Double(amp) * sin(2 * .pi * 180 * t) * (0.6 + 0.4 * sin(2 * .pi * 4 * t)) + 0.002 * u
                    out.append(Float(x))
                } else {
                    out.append(Float(Double(amp) * u))
                }
            }
        }
        return out
    }

    /// Feeds 20 ms frames; returns (event, frame index) up to and including the first end/max.
    static func run(_ ep: inout Endpointer, _ x: [Float]) -> [(Endpointer.Event, Int)] {
        var events: [(Endpointer.Event, Int)] = []
        var i = 0, k = 0
        while i + ep.frameSize <= x.count {
            if let e = ep.feed(Array(x[i..<(i + ep.frameSize)])) {
                events.append((e, k))
                if e == .end || e == .max { break }
            }
            i += ep.frameSize
            k += 1
        }
        return events
    }
}

final class EndpointerTests: XCTestCase {
    func testConstantsMatchPython() {
        let ep = Endpointer()
        XCTAssertEqual(ep.frameSize, 320)
        XCTAssertEqual(ep.silenceFrames, 35)
        XCTAssertEqual(ep.minSpeechFrames, 10)
        XCTAssertEqual(ep.maxFrames, 1500)
        XCTAssertEqual(ep.preRollFrames, 15)
        XCTAssertEqual(ep.ratio, 3.5)
        XCTAssertEqual(ep.floorMin, 1e-4)
    }

    func testSilenceSpeechSilenceGivesSpeechThenEnd() {
        // Python: [('speech', 29), ('end', 154)] floor=0.002250 audio_frames=115 (fast-falling floor, 2026-12-21)
        var ep = Endpointer()
        let x = Signal.make([.noise(0.4, 0.004), .speech(1.2, 0.2), .noise(0.3, 0.004), .speech(0.5, 0.2), .noise(1.2, 0.004)])
        let ev = Signal.run(&ep, x)
        XCTAssertEqual(ev.map(\.0), [.speech, .end])
        XCTAssertEqual(ev.map(\.1), [29, 154])
        XCTAssertEqual(ep.floor!, 0.002250, accuracy: 1e-6)
        XCTAssertEqual(ep.utteranceFrameCount, 115)
        XCTAssertEqual(ep.preRoll.count, 15)        // pre-roll was full when speech began
    }

    func testPythonTestSynthUtterance() {
        // test_voice.py::test_endpointer_finds_start_and_end_with_pre_roll (Gaussian noise replaced by uniform)
        var ep = Endpointer(silenceMs: 700)
        let x = Signal.make([.noise(0.4, 0.0035), .speech(1.2, 0.2), .noise(1.2, 0.0035)], seed: 7)
        let ev = Signal.run(&ep, x)
        XCTAssertEqual(ev.map(\.0), [.speech, .end])
        let startMs = ev[0].1 * 20, endMs = ev[1].1 * 20
        XCTAssert((400...700).contains(startMs), "start \(startMs)")
        XCTAssert((1600 + 650...1600 + 900).contains(endMs), "end \(endMs)")
        let secs = Double(ep.utteranceFrameCount) * 0.02
        XCTAssert((1.4...2.0).contains(secs), "utterance \(secs)")
    }

    func testLongSpeechHitsMax() {
        // Python (max_s=2.0): [('speech', 24), ('max', 99)] audio_frames=90
        var ep = Endpointer(maxSeconds: 2.0)
        let ev = Signal.run(&ep, Signal.make([.noise(0.3, 0.004), .speech(3.0, 0.2)]))
        XCTAssertEqual(ev.map(\.0), [.speech, .max])
        XCTAssertEqual(ev.map(\.1), [24, 99])
        XCTAssertEqual(ep.utteranceFrameCount, 90)
    }

    func testDefaultMaxIs30Seconds() {
        var ep = Endpointer()
        let ev = Signal.run(&ep, Signal.make([.noise(0.3, 0.004), .speech(31, 0.2)]))
        XCTAssertEqual(ev.last?.0, .max)
        XCTAssertEqual(ev.last?.1, 1499)
    }

    func testSilenceOnlyCapsWithoutSpeech() {
        // test_endpointer_caps_length_and_ignores_silence
        var ep = Endpointer(maxSeconds: 1.0)
        var out: [Endpointer.Event?] = []
        let zeros = [Float](repeating: 0, count: 320)
        for _ in 0..<75 { out.append(ep.feed(zeros)) }
        XCTAssertFalse(out.contains(.speech))
        XCTAssertTrue(out.contains(.max))
    }

    func testAdaptiveFloorInNoise() {
        // Python: noisy_room [('speech', 59), ('end', 134)] floor=0.016741; noise_only [] floor=0.028252
        var ep = Endpointer()
        let ev = Signal.run(&ep, Signal.make([.noise(1.0, 0.03), .speech(1.0, 0.5), .noise(1.5, 0.03)]))
        XCTAssertEqual(ev.map(\.0), [.speech, .end])
        XCTAssertEqual(ev.map(\.1), [59, 134])
        XCTAssertEqual(ep.floor!, 0.016741, accuracy: 1e-5)   // a little under the RMS of ±0.03 uniform noise (0.0173): it falls fast

        // Loud steady noise alone (~ -31 dBFS, far above the absolute minimum) never counts as speech.
        var ep2 = Endpointer()
        XCTAssertTrue(Signal.run(&ep2, Signal.make([.noise(3.0, 0.05)])).isEmpty)
        XCTAssertEqual(ep2.floor!, 0.028252, accuracy: 1e-5)
    }

    func testSpeechAtSampleZeroIsNotDetected() {
        // Since the fast-falling floor (2026-12-21) real speech from frame 1 is found (0/66 clips missed, was
        // 22/66): the first gap between words pulls the floor down. This synthetic signal is a steady tone whose
        // modulation never dips 3.5x, so it is still not "loud"; VoiceCapture transcribes everything anyway.
        var ep = Endpointer()
        XCTAssertTrue(Signal.run(&ep, Signal.make([.speech(1.0, 0.2), .noise(1.0, 0.004)])).isEmpty)
        XCTAssertEqual(ep.floor!, 0.002270, accuracy: 1e-5)
    }

    func testResetStartsOver() {
        var ep = Endpointer()
        let x = Signal.make([.noise(0.4, 0.004), .speech(1.2, 0.2), .noise(1.2, 0.004)])
        let a = Signal.run(&ep, x).map(\.1)
        ep.reset()
        XCTAssertNil(ep.floor)
        XCTAssertEqual(Signal.run(&ep, x).map(\.1), a)
    }
}
