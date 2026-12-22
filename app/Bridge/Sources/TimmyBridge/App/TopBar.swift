import AppKit
import TimmyLogic

/// A panel that can become key (for the text field) without activating Timmy,
/// so typing to Timmy never pulls the user out of their app.
final class KeyablePanel: NSPanel {
    override var canBecomeKey: Bool { !DebugFlags.isolated }
    override var canBecomeMain: Bool { false }
}

/// Remembers where the user dragged one kind of pop-up (UserDefaults; a hidden test run uses its own keys,
/// and an isolated one only its own memory, so copies running side by side can't move each other's bar).
struct PopupPlacer {
    static let bar = PopupPlacer("bar"), card = PopupPlacer("card")
    private static var isolatedSpots: [String: PopupSpot] = [:]
    private let key: String
    private init(_ name: String) { key = (DebugFlags.offscreen ? "debugPopupSpot." : "popupSpot.") + name }

    var spot: PopupSpot? {
        get {
            if DebugFlags.isolated { return Self.isolatedSpots[key] }
            guard let v = UserDefaults.standard.array(forKey: key) as? [Double], v.count == 2 else { return nil }
            return PopupSpot(dx: v[0], dy: v[1])
        }
        nonmutating set {
            if DebugFlags.isolated { Self.isolatedSpots[key] = newValue; return }
            if let s = newValue { UserDefaults.standard.set([Double(s.dx), Double(s.dy)], forKey: key) }
            else { UserDefaults.standard.removeObject(forKey: key) }
        }
    }

    func frame(size: NSSize, on screen: NSScreen, fallback: PopupPlacer? = nil) -> NSRect {
        PopupSpot.frame(size: size, spot: spot ?? fallback?.spot, screen: screen.frame,
                        visible: screen.visibleFrame, top: transientTop(on: screen))
    }

    /// The user let go of `panel`: keep it on screen there and remember the spot.
    func dropped(_ panel: NSPanel) {
        let f = panel.frame, mid = NSPoint(x: f.midX, y: f.midY)
        guard let screen = NSScreen.screens.first(where: { NSMouseInRect(mid, $0.frame, false) }) ?? panel.screen ?? activeScreen()
        else { return }
        spot = PopupSpot.from(f, screen: screen.frame, top: transientTop(on: screen))
        panel.setFrame(frame(size: f.size, on: screen), display: true)
    }
}

/// The result bar (spec 11.3): one glass pill at the top center. It shows what Timmy hears, takes typed requests, says
/// what it is doing, and then grows with the answer as the words arrive.
final class TopBar: NSObject, NSTextFieldDelegate, NSWindowDelegate {
    enum Mode: Equatable { case hidden, listening, input, status, streaming, answer }

    var onSubmit: ((String) -> Void)?
    var onCancelInput: (() -> Void)?
    /// Esc in the text field, and closing the bar with the mouse.
    var onEscape: (() -> Void)?
    var onUserClose: (() -> Void)?
    /// Our text field became key (true) or stopped being key (false).
    var onInputKeyChange: ((Bool) -> Void)?
    /// "Open in panel" was clicked: the full chat for an answer, the live steps while working.
    var onExpand: ((_ answered: Bool) -> Void)?
    /// The voice key as text, for the listening hint.
    var voiceKey: () -> String = { "the voice key" }
    /// Setting: how long answers stay (AnswerTiming).
    var holdFactor: () -> Double = { 1 }

    private(set) var mode: Mode = .hidden
    /// A confirmation or takeover card is up in the bar's place: the working pill steps aside for it.
    var covered = false { didSet { if covered != oldValue { coverChanged() } } }

    private let panel: KeyablePanel
    private let fx: PopupSurface
    private let dot = DotView(frame: NSRect(x: 0, y: 0, width: 22, height: 22))
    private let body = AnswerText()
    private let hint = makeLabel("", size: 11, color: Look.soft, wraps: false)
    private let field = NSTextField()
    private var copyButton: NSButton!
    private var expandButton: NSButton!
    private var dismissTimer: Timer?
    private var hovering = false
    private var source = ""
    private var holdSeconds: TimeInterval?
    private var speaking = false

    private var w = Spring(120), h = Spring(TopBar.pill)
    private var link: CADisplayLink?
    private var ticker: Timer?
    private var lastTick: CFTimeInterval = 0
    private(set) var stats = BarStats()

    static let pill: CGFloat = 40
    static let maxWidth: CGFloat = 560
    private static let maxText: CGFloat = 320
    private static let left: CGFloat = 42, right: CGFloat = 14, button: CGFloat = 26

    override init() {
        (panel, fx) = makeTransientPanel(size: NSSize(width: 120, height: TopBar.pill))
        super.init()
        panel.delegate = self
        panel.setAccessibilityLabel("Timmy")
        hint.lineBreakMode = .byTruncatingTail
        field.placeholderString = "Ask Timmy…"
        field.font = .systemFont(ofSize: 16)
        field.isBordered = false
        field.drawsBackground = false
        field.focusRingType = .none
        field.delegate = self
        field.target = self
        field.action = #selector(submit)
        field.cell?.isScrollable = true
        field.cell?.wraps = false
        field.setAccessibilityLabel("Ask Timmy")
        copyButton = iconButton("doc.on.doc", "Copy the answer", #selector(copyAnswer))
        expandButton = iconButton("arrow.up.left.and.arrow.down.right", "Open in Timmy's panel", #selector(expand))
        for v in [dot, body, hint, field, copyButton, expandButton] as [NSView] { fx.content.addSubview(v) }
        fx.scroller = body
        fx.onHover = { [weak self] inside in self?.hover(inside) }
        fx.onClick = { [weak self] p in self?.clicked(p) }
        fx.onDropped = { [weak self] in
            guard let self else { return }
            PopupPlacer.bar.dropped(self.panel)
            self.hover(NSMouseInRect(NSEvent.mouseLocation, self.panel.frame, false))
            self.layout()
        }
        // A display was unplugged, or the resolution changed: come back on screen.
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil,
                                               queue: .main) { [weak self] _ in
            if let self, self.mode != .hidden { self.layout() }
        }
    }

    private func iconButton(_ symbol: String, _ label: String, _ action: Selector) -> NSButton {
        let b = FirstClickButton(image: NSImage(systemSymbolName: symbol, accessibilityDescription: label) ?? NSImage(),
                                 target: self, action: action)
        b.isBordered = false
        b.symbolConfiguration = .init(pointSize: 12, weight: .medium)
        b.contentTintColor = Look.soft
        b.toolTip = label
        b.setAccessibilityLabel(label)
        return b
    }

    // MARK: modes

    /// What the microphone has heard so far.
    func showListening(_ partial: String) {
        enter(.listening, dot: .listening)
        source = partial.isEmpty ? "Listening…" : partial
        hint.stringValue = "\(voiceKey()) sends  ·  esc discards"
        layout()
        show()
    }

    func setLevel(_ v: Float) {
        guard mode == .listening, !Look.reduceMotion else { return }
        dot.level = CGFloat(min(max(v, 0), 1))
    }

    func showInput() {
        enter(.input, dot: .idle)
        field.stringValue = ""
        hint.stringValue = "return sends  ·  esc cancels"
        layout()
        if !DebugFlags.offscreen { panel.alphaValue = 1 }
        guard !DebugFlags.isolated else { return panel.orderFrontRegardless() }   // a test never takes the user's keyboard
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(field)
    }

    /// A compact line while working. `heard`: the voice request, kept in view underneath.
    func showStatus(_ text: String, heard: String = "") {
        guard mode != .input else { return }
        enter(.status, dot: .thinking)
        source = text
        hint.stringValue = heard
        layout()
        show()
        debugOnStatus?(body.string)
    }

    /// The answer so far, exactly as the model has written it.
    func showStreaming(_ text: String) {
        guard mode != .input else { return }
        let t = CACurrentMediaTime()
        enter(.streaming, dot: .thinking)
        source = text
        hint.stringValue = ""
        layout()
        body.follow()
        show()
        stats.token(CACurrentMediaTime() - t)
        debugOnWords?(body.string)
    }

    /// The finished answer. `announce`: read it to VoiceOver (not when Timmy says it aloud).
    func showAnswer(_ text: String, isError: Bool = false, seconds: TimeInterval? = nil, announce: Bool = true) {
        if mode == .input { dropKey() }
        enter(.answer, dot: isError ? .error : .idle)
        source = text
        hint.stringValue = ""
        layout()
        show()
        holdSeconds = seconds ?? AnswerTiming.seconds(text, factor: holdFactor())
        scheduleDismiss(holdSeconds)
        if announce && NSWorkspace.shared.isVoiceOverEnabled {
            NSAccessibility.post(element: panel, notification: .announcementRequested, userInfo: [
                .announcement: (isError ? "Timmy had a problem. " : "") + MarkdownLite.plain(text),
                .priority: NSAccessibilityPriorityLevel.high.rawValue])
        }
    }

    // MARK: speech

    func speechStarted() {
        guard mode == .answer else { return }
        speaking = true
        dot.set(.speaking)
        cancelDismiss()
    }

    /// The sentence that starts to play right now.
    @discardableResult
    func speechSentence(_ text: String) -> NSRange? {
        guard mode == .answer, speaking else { return nil }
        return body.speak(text)
    }

    func speechEnded() {
        guard speaking else { return }
        speaking = false
        body.clearSpoken()
        guard mode == .answer else { return }
        dot.set(.idle)
        scheduleDismiss(holdSeconds)
    }

    // MARK: showing and hiding

    private func enter(_ m: Mode, dot state: DotState) {
        if m != mode {
            // Growth only ever ratchets up within one mode; a new mode starts from what it needs.
            if Look.reduceMotion && mode != .hidden { crossFade() }
            if mode == .hidden { w = Spring(72); h = Spring(TopBar.pill); stats = BarStats() }
            floorWidth = m == .answer && mode == .streaming ? floorWidth : (m == .streaming && mode == .status ? w.target : 0)
            floorHeight = m == .answer && mode == .streaming ? floorHeight : 0
            mode = m
        }
        if m != .answer { speaking = false }
        cancelDismiss()
        dot.level = nil
        dot.set(state)
    }

    private func crossFade() {
        let t = CATransition()
        t.type = .fade
        t.duration = 0.18
        fx.content.wantsLayer = true
        fx.content.layer?.add(t, forKey: "mode")
    }

    private func show() {
        if covered && (mode == .status || mode == .streaming) { return }
        if !panel.isVisible || panel.alphaValue < 1 { Popup.fadeIn(panel) }
    }

    private func coverChanged() {
        guard mode == .status || mode == .streaming else { return }
        if covered { Popup.fadeOut(panel) { [weak self] in self?.covered ?? true } } else { show() }
    }

    func hide() {
        let wasInput = mode == .input
        mode = .hidden
        speaking = false
        cancelDismiss()
        stopAnimating()
        if wasInput {
            panel.orderOut(nil)      // at once: the user's app gets its keyboard back
            onInputKeyChange?(false)
        } else {
            Popup.fadeOut(panel) { [weak self] in self?.mode == .hidden }
        }
    }

    /// Give keyboard focus back to the user's app (ordering a key window out
    /// hands key status back; ordering it in again without making it key).
    private func dropKey() {
        guard panel.isKeyWindow else { onInputKeyChange?(false); return }
        panel.orderOut(nil)
        panel.orderFrontRegardless()
        onInputKeyChange?(false)
    }

    var isInputKey: Bool { mode == .input && panel.isKeyWindow }

    // MARK: layout

    private var floorWidth: CGFloat = 0, floorHeight: CGFloat = 0

    /// Place everything for the size the bar is heading for, then let it spring there.
    private func layout() {
        let input = mode == .input
        let buttons: [NSButton] = mode == .answer ? [copyButton, expandButton]
            : (mode == .status || mode == .streaming ? [expandButton] : [])
        for b in [copyButton!, expandButton!] { b.isHidden = !buttons.contains(b) }
        let trailing = TopBar.right + (buttons.isEmpty ? 0 : CGFloat(buttons.count) * TopBar.button + 2)
        let inner = TopBar.maxWidth - TopBar.left - trailing
        field.isHidden = !input
        body.isHidden = input
        hint.isHidden = hint.stringValue.isEmpty
        hint.sizeToFit()

        var width = TopBar.maxWidth, height = TopBar.pill
        if input {
            let hw = ceil(hint.frame.width)
            field.frame = NSRect(x: TopBar.left, y: 9, width: width - TopBar.left - hw - 28, height: 22)
            hint.frame = NSRect(x: width - hw - 16, y: 13, width: hw, height: 14)
        } else {
            let soft = mode == .status || source == "Listening…"
            let need = body.set(source, streaming: mode == .streaming || mode == .listening,
                                color: soft ? Look.soft : .labelColor, width: inner)
            let textH = min(TopBar.maxText, need.height)
            let hintW = hint.isHidden ? 0 : min(inner, ceil(hint.frame.width))
            width = max(floorWidth, min(TopBar.maxWidth, TopBar.left + max(need.width, hintW, 24) + trailing + 2))
            let hintH: CGFloat = hint.isHidden ? 0 : 17
            height = max(floorHeight, TopBar.pill, textH + hintH + 22)
            let y = need.height < 24 && hintH == 0 ? (TopBar.pill - need.height) / 2 : 11
            body.frame = NSRect(x: TopBar.left, y: y, width: inner, height: textH)
            hint.frame = NSRect(x: TopBar.left - 2, y: y + textH + 3, width: hintW, height: 14)   // labels inset their text by 2
            if mode == .streaming || mode == .listening { floorWidth = width; floorHeight = height }
        }
        dot.frame = NSRect(x: 12, y: 9, width: 22, height: 22)
        for (i, b) in buttons.enumerated() {
            b.frame = NSRect(x: width - TopBar.right + 4 - CGFloat(buttons.count - i) * TopBar.button, y: 7,
                             width: TopBar.button, height: TopBar.button)
        }
        w.target = width
        h.target = height
        if Look.reduceMotion { w = Spring(width); h = Spring(height) }
        if w.settled && h.settled { stopAnimating(); place() } else { animate(); place() }
    }

    private func place() {
        let size = NSSize(width: 2 * (w.value / 2).rounded(), height: h.value.rounded())
        fx.cornerRadius = PillShape.cornerRadius(height: size.height)
        let old = fx.content.bounds.width
        panel.setFrame(target(size), display: false)
        // Buttons ride on the right edge while it moves, and the text is cut off before them.
        let shown = [copyButton!, expandButton!].filter { !$0.isHidden }.count
        body.frame.size.width = max(0, size.width - TopBar.left - TopBar.right - (shown == 0 ? 0 : CGFloat(shown) * TopBar.button))
        for b in [copyButton!, expandButton!] where !b.isHidden {
            let i: CGFloat = b === copyButton ? 2 : 1
            b.frame.origin.x = size.width - TopBar.right + 4 - i * TopBar.button
        }
        if old != size.width || !w.settled { panel.invalidateShadow() }
    }

    private func target(_ size: NSSize) -> NSRect {
        if fx.dragging {      // the text changed mid-drag: stay in the user's hand
            let f = panel.frame
            return NSRect(x: (f.midX - size.width / 2).rounded(), y: f.maxY - size.height, width: size.width, height: size.height)
        }
        // Stay on the display it's already on; a new pop-up or question opens where the pointer is.
        guard let screen = (panel.isVisible && mode != .input ? panel.screen : nil) ?? activeScreen() else { return panel.frame }
        return PopupPlacer.bar.frame(size: size, on: screen)
    }

    private func animate() {
        guard link == nil && ticker == nil else { return }
        lastTick = CACurrentMediaTime()
        if DebugFlags.offscreen {      // a concealed window gets no display callbacks
            ticker = Timer.scheduledTimer(withTimeInterval: 1 / 60, repeats: true) { [weak self] _ in self?.tick() }
        } else {
            link = fx.displayLink(target: self, selector: #selector(tick))
            link?.add(to: .main, forMode: .common)
        }
    }

    @objc private func tick() {
        let now = CACurrentMediaTime(), dt = now - lastTick
        lastTick = now
        w.step(CGFloat(dt))
        h.step(CGFloat(dt))
        place()
        stats.frame(gap: dt, work: CACurrentMediaTime() - now)
        if w.settled && h.settled { stopAnimating() }
    }

    private func stopAnimating() {
        link?.invalidate()
        link = nil
        ticker?.invalidate()
        ticker = nil
    }

    var isAnimating: Bool { link != nil || ticker != nil }

    /// Where the bar is, or is heading (cards keep clear of it). Nil when it isn't showing.
    var frame: NSRect? {
        if mode == .hidden || (covered && (mode == .status || mode == .streaming)) { return nil }
        return target(NSSize(width: w.target, height: h.target))
    }
    var debugFx: PopupSurface { fx }
    var debugOnWords: ((String) -> Void)?
    var debugOnStatus: ((String) -> Void)?
    func debugType(_ text: String, at i: Int = 0) {
        guard mode == .input else { return }
        guard i < text.count else { submit(); return }
        field.stringValue = String(text.prefix(i + 1))
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.07) { [weak self] in self?.debugType(text, at: i + 1) }
    }
    var debugText: String { mode == .input ? field.stringValue : body.string }
    var debugSpoken: String? { body.spokenText }
    func snapshot(to path: String) { fx.snapshot(to: path) }
    /// Jump to where the springs are heading (self-tests).
    func debugClick() { clicked(NSPoint(x: -1, y: -1)) }
    func debugSettle() { w = Spring(w.target); h = Spring(h.target); stopAnimating(); place() }

    // MARK: clicks

    private func clicked(_ p: NSPoint) {
        guard mode == .answer else { return }
        if let url = body.link(at: p, in: fx.content) {
            alog("bar: opening a link")
            NSWorkspace.shared.open(url)
            return
        }
        hide()
        onUserClose?()
    }

    @objc private func expand() {
        let answered = mode == .answer
        onExpand?(answered)
        if answered { hide() }
    }

    @objc private func copyAnswer() {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(MarkdownLite.copyText(source), forType: .string)
        copyButton.image = NSImage(systemSymbolName: "checkmark", accessibilityDescription: "Copied")
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { [weak self] in
            self?.copyButton.image = NSImage(systemSymbolName: "doc.on.doc", accessibilityDescription: "Copy the answer")
        }
    }

    // MARK: dismiss

    private func scheduleDismiss(_ s: TimeInterval?) {
        cancelDismiss()
        guard let s, !hovering, !speaking else { return }
        dismissTimer = Timer.scheduledTimer(withTimeInterval: s, repeats: false) { [weak self] _ in
            if self?.mode == .answer, self?.fx.dragging == false { self?.hide() }
        }
    }

    private func cancelDismiss() {
        dismissTimer?.invalidate()
        dismissTimer = nil
    }

    private func hover(_ inside: Bool) {
        if fx.dragging { return }      // sorted out when it's dropped
        hovering = inside
        guard mode == .answer else { return }
        if inside { cancelDismiss() } else { scheduleDismiss(holdSeconds.map { min($0, 3) }) }
    }

    var willDismiss: Bool { dismissTimer != nil }

    // MARK: input

    @objc private func submit() {
        guard mode == .input else { return }
        let text = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.isEmpty { return }
        field.stringValue = ""
        mode = .status
        dropKey()
        onSubmit?(text)
    }

    /// `-debugInput YES`: log the field's length (never its text) to check typing reaches it.
    func controlTextDidChange(_ obj: Notification) {
        if LaunchArgs.bool("debugInput") { alog("debug: text input has \(field.stringValue.count) chars") }
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy sel: Selector) -> Bool {
        if sel == #selector(NSResponder.cancelOperation(_:)) {
            cancelInput()
            onEscape?()
            return true
        }
        return false
    }

    func cancelInput() {
        guard mode == .input else { return }
        hide()
        onCancelInput?()
    }

    func windowDidBecomeKey(_ notification: Notification) {
        if mode == .input { onInputKeyChange?(true) }
    }

    func windowDidResignKey(_ notification: Notification) {
        onInputKeyChange?(false)
        // Clicking elsewhere while typing cancels the input, like other launcher bars.
        if mode == .input { cancelInput(); onUserClose?() }
    }
}

/// What the bar cost to draw (docs/measurements): kept in memory, logged with `-debugBarStats YES`.
struct BarStats {
    private(set) var tokens = 0, frames = 0
    private(set) var clumped = 0, lastToken = 0.0      // tokens that came within 3 ms of the one before
    private(set) var tokenWork = 0.0, tokenMax = 0.0, frameWork = 0.0, frameMax = 0.0, gapMax = 0.0

    mutating func token(_ s: Double) {
        let now = CACurrentMediaTime()
        if now - s - lastToken < 0.003 { clumped += 1 }
        lastToken = now
        tokens += 1; tokenWork += s; tokenMax = max(tokenMax, s)
    }
    mutating func frame(gap: Double, work: Double) {
        frames += 1; frameWork += work; frameMax = max(frameMax, work); gapMax = max(gapMax, gap)
    }

    var line: String {
        String(format: "tokens=%d clumped=%d avg=%.2fms max=%.2fms · frames=%d avg=%.2fms max=%.2fms longest gap=%.1fms",
               tokens, clumped, 1000 * tokenWork / Double(max(1, tokens)), 1000 * tokenMax,
               frames, 1000 * frameWork / Double(max(1, frames)), 1000 * frameMax, 1000 * gapMax)
    }
}
