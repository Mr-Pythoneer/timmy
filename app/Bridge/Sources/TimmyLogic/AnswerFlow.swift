import CoreGraphics
import Foundation

/// Finds the sentence being spoken inside the text on screen. The spoken words can differ ("212 GB" is read as
/// "212 gigabytes"), so it walks both word by word and tolerates misses.
public struct SpeechFollower {
    private let words: [(word: String, range: Range<Int>)]
    private let text: [UInt16]
    private var cursor = 0

    public init(_ shown: String) {
        text = Array(shown.utf16)
        words = SpeechFollower.split(shown)
    }

    /// UTF-16 range on screen for the next spoken sentence, or nil when it can't be placed.
    public mutating func next(_ sentence: String) -> Range<Int>? {
        let spoken = SpeechFollower.split(sentence).map(\.word)
        guard !spoken.isEmpty, cursor < words.count else { return nil }
        if let r = match(spoken, from: cursor) { return r }
        // Lost the place (a sentence was skipped): pick it up again where this one starts.
        for i in words.indices where i > cursor && words[i].word == spoken[0] {
            if let r = match(spoken, from: i) { return r }
        }
        return nil
    }

    private mutating func match(_ spoken: [String], from first: Int) -> Range<Int>? {
        var at = first, hits = 0
        for w in spoken {
            if let i = words[at..<min(at + 6, words.count)].firstIndex(where: { $0.word == w }) { at = i + 1; hits += 1 }
        }
        guard hits > 0, hits * 3 >= spoken.count else { return nil }
        let start = words[first].range.lowerBound
        var end = words[at - 1].range.upperBound
        while end < text.count, let u = Unicode.Scalar(text[end]), ".!?…,;:)\"'”’%".unicodeScalars.contains(u) { end += 1 }
        cursor = at
        return start..<end
    }

    private static func split(_ s: String) -> [(word: String, range: Range<Int>)] {
        var out: [(String, Range<Int>)] = []
        var cur = "", start = 0, pos = 0
        for ch in s {
            let n = ch.utf16.count
            if ch.isLetter || ch.isNumber { if cur.isEmpty { start = pos }; cur += ch.lowercased() } else if !cur.isEmpty {
                out.append((cur, start..<pos)); cur = ""
            }
            pos += n
        }
        if !cur.isEmpty { out.append((cur, start..<pos)) }
        return out
    }
}

/// How long a finished answer stays (spec 11.3: proportional to its length, configurable).
public enum AnswerTiming {
    /// Setting → multiplier; 0 means "until I close it".
    public static let choices: [(title: String, factor: Double)] = [("Short", 0.6), ("Normal", 1), ("Long", 2), ("Until I close it", 0)]

    /// nil: don't dismiss.
    public static func seconds(_ text: String, factor: Double) -> TimeInterval? {
        guard factor > 0 else { return nil }
        let words = Double(text.split(whereSeparator: \.isWhitespace).count)
        return max(3, min(30, max(6, 4 + words * 0.3)) * factor)
    }
}

/// Shape of the pill.
public enum PillShape {
    public static func cornerRadius(height: CGFloat) -> CGFloat { min(height / 2, 24) }

    /// Distance from the top of the display to a pop-up: under the menu bar and clear of the notch, also in
    /// full screen, where the menu bar is hidden but the notch isn't.
    public static func topInset(menuBar: CGFloat, notch: CGFloat) -> CGFloat { max(menuBar, notch, 24) + 8 }
}
