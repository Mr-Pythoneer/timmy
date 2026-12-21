import Foundation

/// Apple writes spoken times as "at 930" or "at 7.15"; make them "at 9:30" / "at 7:15" so the tools and
/// the calendar read them right. Only after at/by/until/till/from/to/for, and only valid clock times.
/// Port of `core/src/timmy_core/voice/stt.py` `fix_times` (same regex, same rule).
public func fixTimes(_ text: String) -> String {
    let ns = text as NSString
    let matches = fixTimesRegex.matches(in: text, range: NSRange(location: 0, length: ns.length))
    if matches.isEmpty { return text }
    let out = NSMutableString(string: text)
    for m in matches.reversed() {
        let lead = ns.substring(with: m.range(at: 1))
        guard let h = Int(ns.substring(with: m.range(at: 2))),
              let mm = Int(ns.substring(with: m.range(at: 3))),
              h <= 23, mm < 60 else { continue }
        out.replaceCharacters(in: m.range, with: "\(lead)\(h):\(String(format: "%02d", mm))")
    }
    return out as String
}

private let fixTimesRegex = try! NSRegularExpression(
    pattern: #"\b((?:at|by|until|till|from|to|for)\s+)(\d{1,2})[.]?(\d{2})(?!\d)"#,
    options: [.caseInsensitive])
