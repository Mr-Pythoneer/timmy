import AppKit
import TimmyLogic

/// The bar's text: limited Markdown in, styled text out, with the spoken sentence marked. It never takes the mouse
/// itself (the surface does, so the bar drags from anywhere); `link(at:)` answers clicks.
final class AnswerText: NSScrollView {
    private let tv = NSTextView()
    private var follower: SpeechFollower?
    private var spoken: NSRange?
    private var plain: NSAttributedString?      // the text without the mark
    static let size: CGFloat = 15

    init() {
        super.init(frame: .zero)
        drawsBackground = false
        borderType = .noBorder
        hasVerticalScroller = true
        autohidesScrollers = true
        scrollerStyle = .overlay
        verticalScrollElasticity = .none
        tv.isEditable = false
        tv.isSelectable = false
        tv.drawsBackground = false
        tv.textContainerInset = .zero
        tv.textContainer?.lineFragmentPadding = 0
        tv.textContainer?.widthTracksTextView = false
        tv.isVerticallyResizable = false
        tv.linkTextAttributes = [.foregroundColor: Look.link, .underlineStyle: NSUnderlineStyle.single.rawValue]
        documentView = tv
    }

    required init?(coder: NSCoder) { fatalError() }

    var string: String { tv.string }
    var spokenText: String? { spoken.map { (tv.string as NSString).substring(with: $0) } }

    /// Lay `text` out for lines of at most `width`; returns the size it needs.
    @discardableResult
    func set(_ text: String, streaming: Bool, color: NSColor, width: CGFloat) -> NSSize {
        tv.textStorage?.setAttributedString(AnswerText.styled(MarkdownLite.parse(text, streaming: streaming), color: color))
        follower = nil
        spoken = nil
        guard let lm = tv.layoutManager, let tc = tv.textContainer else { return .zero }
        tc.size = NSSize(width: width, height: .greatestFiniteMagnitude)
        lm.ensureLayout(for: tc)
        let used = lm.usedRect(for: tc)
        let s = NSSize(width: ceil(used.maxX) + 1, height: max(18, ceil(used.height)))
        tv.frame = NSRect(x: 0, y: 0, width: width, height: s.height)
        return s
    }

    /// Mark the sentence being spoken, and scroll to it when the text is longer than the bar.
    @discardableResult
    func speak(_ sentence: String) -> NSRange? {
        if follower == nil { follower = SpeechFollower(tv.string) }
        guard let r = follower?.next(sentence) else { return nil }
        clearSpoken()
        let range = NSRange(r)
        guard NSMaxRange(range) <= (tv.string as NSString).length else { return nil }
        plain = tv.attributedString().copy() as? NSAttributedString
        tv.textStorage?.addAttribute(.backgroundColor, value: NSColor.controlAccentColor.withAlphaComponent(0.28), range: range)
        spoken = range
        tv.scrollRangeToVisible(range)
        return range
    }

    func clearSpoken() {
        if spoken != nil, let plain { tv.textStorage?.setAttributedString(plain) }
        spoken = nil
    }

    /// Keep the newest line in view once the text is taller than the bar.
    func follow() {
        let over = tv.frame.height - contentView.bounds.height
        contentView.scroll(to: NSPoint(x: 0, y: max(0, over)))
        reflectScrolledClipView(contentView)
    }

    /// The link under a point given in `view` coordinates.
    func link(at p: NSPoint, in view: NSView) -> URL? {
        guard let lm = tv.layoutManager, let tc = tv.textContainer, let st = tv.textStorage, st.length > 0 else { return nil }
        let q = tv.convert(p, from: view)
        guard tv.visibleRect.contains(q) else { return nil }
        let g = lm.glyphIndex(for: q, in: tc)
        guard lm.boundingRect(forGlyphRange: NSRange(location: g, length: 1), in: tc).insetBy(dx: -2, dy: -2).contains(q) else { return nil }
        return st.attribute(.link, at: lm.characterIndexForGlyph(at: g), effectiveRange: nil) as? URL
    }

    static func styled(_ runs: [MarkdownLite.Run], color: NSColor) -> NSAttributedString {
        let out = NSMutableAttributedString()
        for r in runs {
            var font = r.style.contains(.code) ? NSFont.monospacedSystemFont(ofSize: size - 1.5, weight: r.style.contains(.bold) ? .semibold : .regular)
                : NSFont.systemFont(ofSize: size, weight: r.style.contains(.bold) ? .semibold : .regular)
            if r.style.contains(.italic) { font = NSFontManager.shared.convert(font, toHaveTrait: .italicFontMask) }
            var a: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: color]
            if r.style.contains(.code) { a[.backgroundColor] = NSColor.quaternaryLabelColor }
            if let u = r.link { a[.link] = u }
            out.append(NSAttributedString(string: r.text, attributes: a))
        }
        let s = out.string as NSString
        s.enumerateSubstrings(in: NSRange(location: 0, length: s.length), options: [.byParagraphs]) { line, _, whole, _ in
            let p = NSMutableParagraphStyle()
            p.lineSpacing = 2
            if let line, let mark = line.firstIndex(of: "\u{A0}"), line.distance(from: line.startIndex, to: mark) < 5 {
                p.headIndent = (String(line[...mark]) as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: size)]).width
                p.paragraphSpacingBefore = 2
            }
            out.addAttribute(.paragraphStyle, value: p, range: whole)
        }
        return out
    }
}
