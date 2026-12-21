import Foundation

/// Push-to-talk endpointing over 20 ms frames: a faithful port of
/// `core/src/timmy_core/voice/stt.py` `Endpointer` (same constants, same arithmetic).
///
/// `feed(frame)` -> nil | `.speech` (speech began) | `.end` (silence after speech) | `.max` (length cap).
/// The noise floor starts at the first frame's energy, falls fast on any quieter frame and rises slowly in quiet frames; speech =
/// energy > floor × 3.5 (≈ +11 dB) and above an absolute minimum (`floorMin × 30`). `.end` needs
/// `silenceMs` of quiet after at least `minSpeechMs` of speech. The last `preRollMs` of audio before
/// the detected start is kept (`preRoll`) so first words aren't clipped.
///
/// Difference from Python: the Swift port does not keep the whole utterance (`kept` / `audio()`),
/// because VoiceKit streams frames to the analyzer as they arrive. It keeps the same counters, so
/// `utteranceFrameCount` equals `len(kept[:keep])` from Python's `audio()`.
public struct Endpointer {
    public enum Event: String { case speech, end, max }

    public let rate: Int
    public let frameMs: Int
    /// Samples per frame (320 at 16 kHz / 20 ms).
    public let frameSize: Int
    public let silenceFrames: Int
    public let minSpeechFrames: Int
    public let maxFrames: Int
    public let preRollFrames: Int
    public let ratio: Double
    public let floorMin: Double

    public private(set) var floor: Double?
    public private(set) var frames = 0
    public private(set) var speechFrames = 0
    public private(set) var quietRun = 0
    public private(set) var started = false
    /// Frames kept since the start of speech, pre-roll included (Python `len(self.kept)`).
    public private(set) var keptFrames = 0
    private var pre: [[Float]] = []

    public init(rate: Int = 16000, frameMs: Int = 20, silenceMs: Int = 700, minSpeechMs: Int = 200,
                maxSeconds: Double = 30.0, preRollMs: Int = 300, ratio: Double = 3.5, floorMin: Double = 1e-4) {
        self.rate = rate
        self.frameMs = frameMs
        self.frameSize = rate * frameMs / 1000
        self.silenceFrames = silenceMs / frameMs
        self.minSpeechFrames = max(1, minSpeechMs / frameMs)
        self.maxFrames = Int(maxSeconds * 1000 / Double(frameMs))
        self.preRollFrames = max(1, preRollMs / frameMs)
        self.ratio = ratio
        self.floorMin = floorMin
    }

    public mutating func reset() {
        floor = nil
        frames = 0
        speechFrames = 0
        quietRun = 0
        started = false
        keptFrames = 0
        pre.removeAll(keepingCapacity: true)
    }

    /// RMS energy, accumulated in Double like numpy's `np.square(f, dtype=np.float64)`.
    public static func energy<C: Collection>(_ f: C) -> Double where C.Element == Float {
        if f.isEmpty { return 0 }
        var s = 0.0
        for x in f { let d = Double(x); s += d * d }
        return (s / Double(f.count)).squareRoot()
    }

    /// Frames of pre-roll (oldest first). After `.speech` this is exactly what Python copies into `kept`.
    public var preRoll: [[Float]] { pre }

    public mutating func feed(_ frame: [Float]) -> Event? {
        frames += 1
        let e = Endpointer.energy(frame)
        if floor == nil {
            floor = Swift.max(e, floorMin)
        } else if e < floor! {
            // Falls fast, rises slowly (same as Python stt.Endpointer, 2026-12-21): if the user is already
            // talking in the first frame, the first dip between words pulls the seed down to the room's level.
            floor = Swift.max(floorMin, 0.3 * floor! + 0.7 * e)
        }
        let loud = e > Swift.max(floor! * ratio, floorMin * 30)
        if !loud {                                   // adapt the floor in quiet frames only
            floor = 0.95 * floor! + 0.05 * Swift.max(e, floorMin)
        }
        if !started {
            pre.append(frame)
            if pre.count > preRollFrames { pre.removeFirst(pre.count - preRollFrames) }
            if loud {
                speechFrames += 1
                if speechFrames >= minSpeechFrames {
                    started = true
                    keptFrames = pre.count
                    quietRun = 0
                    return .speech
                }
            } else {
                speechFrames = 0
            }
            if frames >= maxFrames { return .max }
            return nil
        }
        keptFrames += 1
        if loud {
            quietRun = 0
        } else {
            quietRun += 1
            if quietRun >= silenceFrames { return .end }
        }
        if frames >= maxFrames { return .max }
        return nil
    }

    /// Length (frames) of Python's `audio()`: pre-roll + speech, minus all but 200 ms of the trailing quiet.
    public var utteranceFrameCount: Int {
        keptFrames == 0 ? 0 : keptFrames - Swift.max(0, quietRun - 10)
    }
}
