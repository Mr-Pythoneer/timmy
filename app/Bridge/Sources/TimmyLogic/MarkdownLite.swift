import Foundation

/// The little Markdown the result bar shows (spec 11.3): bold, italic, lists, inline code, links. Headings become
/// bold; everything else stays plain text. Links are http(s) only, and one whose text hides where it goes gets
/// its host appended, because answers can quote web pages.
public enum MarkdownLite {
    public struct Style: OptionSet, Hashable {
        public let rawValue: Int
        public init(rawValue: Int) { self.rawValue = rawValue }
        public static let bold = Style(rawValue: 1), italic = Style(rawValue: 2), code = Style(rawValue: 4)
    }

    public struct Run: Equatable {
        public var text: String
        public var style: Style
        public var link: URL?
        public init(_ text: String, _ style: Style = [], link: URL? = nil) { self.text = text; self.style = style; self.link = link }
    }

    /// `streaming`: the text is still arriving, so an unclosed ** or ` styles the rest instead of showing as is.
    public static func parse(_ text: String, streaming: Bool = false) -> [Run] {
        var out: [Run] = []
        var fenced = false
        let lines = text.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: "\n")
        for (i, raw) in lines.enumerated() {
            var line = raw
            if line.trimmingCharacters(in: .whitespaces).hasPrefix("```") { fenced.toggle(); continue }
            if i > 0 && !out.isEmpty { add(&out, Run("\n")) }
            if fenced { add(&out, Run(line, .code)); continue }
            // A list or heading mark that just arrived: wait for what follows it.
            if streaming, i == lines.count - 1, line.range(of: #"^\s*([-*•]|#{1,6})\s*$"#, options: .regularExpression) != nil { continue }
            var base: Style = []
            if let r = line.range(of: #"^\s*#{1,6}\s+"#, options: .regularExpression) {
                line.removeSubrange(r)
                base = .bold
            } else if let r = line.range(of: #"^\s*[-*•]\s+"#, options: .regularExpression) {
                line.removeSubrange(r)
                add(&out, Run("•\u{00A0}"))
            } else if let r = line.range(of: #"^\s*\d{1,3}[.)]\s+"#, options: .regularExpression) {
                add(&out, Run(line[r].trimmingCharacters(in: .whitespaces) + "\u{00A0}"))
                line.removeSubrange(r)
            }
            inline(Array(line), base, streaming, &out)
        }
        while let last = out.last, last.text.allSatisfy(\.isNewline) { out.removeLast() }
        return out
    }

    public static func plain(_ text: String) -> String { parse(text).map(\.text).joined() }

    /// For the clipboard: plain text, with the address after a link whose text isn't the address.
    public static func copyText(_ text: String) -> String {
        var out = ""
        for r in parse(text) {
            out += r.text
            if let u = r.link, u.absoluteString != r.text { out += " <\(u.absoluteString)>" }
        }
        return out.replacingOccurrences(of: "\u{A0}", with: " ")
    }

    private static func add(_ out: inout [Run], _ r: Run) {
        guard !r.text.isEmpty else { return }
        if let l = out.last, l.style == r.style, l.link == r.link { out[out.count - 1].text += r.text } else { out.append(r) }
    }

    private static func inline(_ s: [Character], _ base: Style, _ streaming: Bool, _ out: inout [Run]) {
        var i = 0
        var buf = ""
        func flush(_ out: inout [Run]) { add(&out, Run(buf, base)); buf = "" }
        while i < s.count {
            let c = s[i]
            if c == "\\", i + 1 < s.count, "\\`*_[]#-".contains(s[i + 1]) { buf.append(s[i + 1]); i += 2; continue }
            if c == "`" {
                if let e = find("`", s, i + 1), e > i + 1 {
                    flush(&out); add(&out, Run(String(s[(i + 1)..<e]), base.union(.code))); i = e + 1; continue
                } else if streaming, find("`", s, i + 1) == nil {
                    flush(&out); add(&out, Run(String(s[(i + 1)...]), base.union(.code))); return
                }
            }
            if c == "*" || c == "_" {
                let double = i + 1 < s.count && s[i + 1] == c
                let n = double ? 2 : 1, mark = String(repeating: String(c), count: n)
                let start = i + n
                let opens = start < s.count && !s[start].isWhitespace && (c == "*" || i == 0 || !isWord(s[i - 1]))
                if opens {
                    var e = find(mark, s, start)
                    while let x = e, x == start || s[x - 1].isWhitespace || (c == "_" && x + n < s.count && isWord(s[x + n]))
                            || (n == 1 && x + 1 < s.count && s[x + 1] == c) {
                        e = find(mark, s, x + (n == 1 && x + 1 < s.count && s[x + 1] == c ? 2 : 1))
                    }
                    let style = base.union(double ? .bold : .italic)
                    if let e {
                        flush(&out); inline(Array(s[start..<e]), style, false, &out); i = e + n; continue
                    } else if streaming {
                        flush(&out); inline(Array(s[start...]), style, true, &out); return
                    }
                } else if streaming && start == s.count {      // a marker that just arrived: wait for what follows
                    break
                }
            }
            if c == "[", let close = find("](", s, i + 1), let end = find(")", s, close + 2) {
                let label = String(s[(i + 1)..<close]), target = String(s[(close + 2)..<end])
                flush(&out)
                if let url = web(target) {
                    add(&out, Run(label.isEmpty ? target : label, base, link: url))
                    if let h = url.host, !label.isEmpty, !label.lowercased().contains(h.replacingOccurrences(of: "www.", with: "").lowercased()) {
                        add(&out, Run(" (\(h))", base))
                    }
                } else {
                    add(&out, Run(label, base))
                }
                i = end + 1
                continue
            }
            if c == "[", streaming, find("]", s, i + 1).map({ $0 == s.count - 1 || s[$0 + 1] == "(" }) ?? true { break }   // a link still arriving
            if c == "h", i == 0 || !isWord(s[i - 1]) {
                var e = i
                while e < s.count, !s[e].isWhitespace, !"<>\"`*".contains(s[e]) { e += 1 }
                while e > i, ".,;:!?)]'".contains(s[e - 1]) { e -= 1 }
                let word = String(s[i..<e])
                if word.hasPrefix("http://") || word.hasPrefix("https://"), let url = web(word) {
                    flush(&out); add(&out, Run(word, base, link: url)); i = e; continue
                }
            }
            buf.append(c)
            i += 1
        }
        flush(&out)
    }

    private static func isWord(_ c: Character) -> Bool { c.isLetter || c.isNumber }

    private static func web(_ s: String) -> URL? {
        guard let u = URL(string: s.trimmingCharacters(in: .whitespaces)), let sch = u.scheme?.lowercased(),
              sch == "http" || sch == "https", let h = u.host, !h.isEmpty, u.user == nil else { return nil }
        return u
    }

    private static func find(_ m: String, _ s: [Character], _ from: Int) -> Int? {
        let k = Array(m)
        guard from >= 0, s.count >= k.count, from <= s.count - k.count else { return nil }
        for i in from...(s.count - k.count) where Array(s[i..<(i + k.count)]) == k { return i }
        return nil
    }
}
