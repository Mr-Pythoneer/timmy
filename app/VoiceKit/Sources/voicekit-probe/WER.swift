import Foundation

/// Port of app/SpeechCLI/bench/bench_apple.py normalize()/wer() so VoiceKit and timmy-stt are scored
/// the same way (`bench --check-python` compares the two on every clip).
enum WER {
    static let ones = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
        + "fourteen fifteen sixteen seventeen eighteen nineteen").split(separator: " ").map(String.init)
    static let tens = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split(separator: " ").map(String.init)

    static func n2w(_ n: Int) -> String {
        if n < 20 { return ones[n] }
        if n < 100 { return tens[n / 10] + (n % 10 == 0 ? "" : " " + ones[n % 10]) }
        if n < 1000 { let r = n % 100; return ones[n / 100] + " hundred" + (r == 0 ? "" : " " + n2w(r)) }
        if n < 1_000_000 { let r = n % 1000; return n2w(n / 1000) + " thousand" + (r == 0 ? "" : " " + n2w(r)) }
        return String(n).map { ones[Int(String($0))!] }.joined(separator: " ")
    }

    static func time(_ h: Int, _ mi: Int) -> String {
        if mi == 0 { return n2w(h) + " o'clock" }
        return n2w(h) + " " + (mi < 10 ? "oh " + n2w(mi) : n2w(mi))
    }

    /// re.sub(pattern, fn, s) with NSRegularExpression (ICU), groups as Strings ("" if unmatched).
    static func sub(_ pattern: String, _ s: String, _ fn: ([String]) -> String) -> String {
        let re = try! NSRegularExpression(pattern: pattern)
        let ns = s as NSString
        var out = ""
        var last = 0
        for m in re.matches(in: s, range: NSRange(location: 0, length: ns.length)) {
            out += ns.substring(with: NSRange(location: last, length: m.range.location - last))
            let groups = (0..<m.numberOfRanges).map { i -> String in
                let r = m.range(at: i)
                return r.location == NSNotFound ? "" : ns.substring(with: r)
            }
            out += fn(groups)
            last = m.range.location + m.range.length
        }
        out += ns.substring(from: last)
        return out
    }

    static func normalize(_ input: String) -> [String] {
        var s = input.lowercased().replacingOccurrences(of: "\u{2019}", with: "'")
        s = sub(#"\b((?:[a-z]\.){2,})"#, s) { $0[1].replacingOccurrences(of: ".", with: "") }
        s = sub(#"(\d+)\s*%"#, s) { $0[1] + " percent" }
        s = s.replacingOccurrences(of: "\u{00f7}", with: " divided by ").replacingOccurrences(of: "\u{00d7}", with: " times ")
        s = sub(#"\b(\d{1,2}):(\d{2})\b"#, s) { time(Int($0[1])!, Int($0[2])!) }
        s = sub(#"\b(at|until|by) (\d{1,2})([0-5]\d)\b"#, s) { $0[1] + " " + time(Int($0[2])!, Int($0[3])!) }
        s = sub(#"([a-z0-9]{2,})\.([a-z]{2,})\b"#, s) { $0[1] + " dot " + $0[2] }
        s = sub(#"\d+"#, s) { " " + n2w(Int($0[0]) ?? 0) + " " }
        s = s.replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: "'", with: "")
        s = sub(#"[^a-z0-9 ]+"#, s) { _ in " " }
        s = sub(#"\b(\w+) o clock\b"#, s) { $0[1] + " oclock" }
        return s.split(separator: " ").map(String.init)
    }

    static func editDistance(_ a: [String], _ b: [String]) -> Int {
        var prev = Array(0...b.count)
        for (i, x) in a.enumerated() {
            var cur = [i + 1]
            for (j, y) in b.enumerated() {
                cur.append(min(prev[j + 1] + 1, cur[j] + 1, prev[j] + (x != y ? 1 : 0)))
            }
            prev = cur
        }
        return prev[b.count]
    }

    static func wer(ref: String, hyp: String) -> Double {
        let r = normalize(ref), h = normalize(hyp)
        return Double(editDistance(r, h)) / Double(max(1, r.count))
    }
}
