import AppKit
import TimmyLogic

/// A panel that can become key (for the text field) without activating Timmy,
/// so typing to Timmy never pulls the user out of their app.
final class KeyablePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

/// Remembers where the user dragged one kind of pop-up (UserDefaults; a hidden test run uses its own keys).
struct PopupPlacer {
    static let bar = PopupPlacer("bar"), card = PopupPlacer("card")
    private let key: String
    private init(_ name: String) { key = (DebugFlags.offscreen ? "debugPopupSpot." : "popupSpot.") + name }

    var spot: PopupSpot? {
        get {
            guard let v = UserDefaults.standard.array(forKey: key) as? [Double], v.count == 2 else { return nil }
            return PopupSpot(dx: v[0], dy: v[1])
        }
        nonmutating set {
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

/// Material view that reports hover and clicks (answer: hover pauses, click dismisses), and that
/// drags its window from anywhere except a button or the text field.
final class HoverEffectView: NSVisualEffectView {
    var onHover: ((Bool) -> Void)?
    var onClick: (() -> Void)?
    /// Set to make the window draggable; called when the user lets go.
    var onDropped: (() -> Void)?
    /// Cards only move for a real mouse, so nothing scripted can slide Allow under the pointer.
    var humanDragOnly = false
    private(set) var dragging = false
    private var grab: (mouse: NSPoint, topLeft: NSPoint)?
    private var area: NSTrackingArea?

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let area { removeTrackingArea(area) }
        let a = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                               owner: self, userInfo: nil)
        addTrackingArea(a)
        area = a
    }

    override func mouseEntered(with event: NSEvent) { onHover?(true) }
    override func mouseExited(with event: NSEvent) { onHover?(false) }
    override func mouseDown(with event: NSEvent) {
        press(at: NSEvent.mouseLocation, movable: !humanDragOnly || HumanOnlyButton.isHardware(event))
    }
    override func mouseDragged(with event: NSEvent) { move(to: NSEvent.mouseLocation) }
    override func mouseUp(with event: NSEvent) { release() }

    /// Labels and empty space belong to the background, so the whole surface can be grabbed.
    override func hitTest(_ point: NSPoint) -> NSView? {
        guard let v = super.hitTest(point) else { return nil }
        if let t = v as? NSTextField, !t.isEditable, !t.isSelectable, t.isDescendant(of: self), t.enclosingScrollView == nil { return self }
        return v
    }

    func press(at p: NSPoint, movable: Bool) {
        dragging = false
        grab = movable ? window.map { (p, NSPoint(x: $0.frame.minX, y: $0.frame.maxY)) } : nil
    }

    func move(to p: NSPoint) {
        guard onDropped != nil, let g = grab, let w = window else { return }
        let dx = p.x - g.mouse.x, dy = p.y - g.mouse.y
        if !dragging && hypot(dx, dy) < 4 { return }      // a click with a shaky hand is still a click
        dragging = true
        w.setFrameTopLeftPoint(NSPoint(x: g.topLeft.x + dx, y: g.topLeft.y + dy))
    }

    func release() {
        grab = nil
        guard dragging else { onClick?(); return }
        dragging = false
        onDropped?()
    }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

func makeTransientPanel(size: NSSize) -> (KeyablePanel, HoverEffectView) {
    let panel = KeyablePanel(contentRect: NSRect(origin: .zero, size: size),
                             styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    panel.isFloatingPanel = true
    panel.level = .statusBar
    panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    panel.hidesOnDeactivate = false
    panel.becomesKeyOnlyIfNeeded = true
    panel.isOpaque = false
    panel.backgroundColor = .clear
    panel.hasShadow = true
    panel.isMovable = false
    panel.animationBehavior = .utilityWindow
    let fx = HoverEffectView(frame: NSRect(origin: .zero, size: size))
    fx.material = .hudWindow
    fx.blendingMode = .behindWindow
    fx.state = .active
    fx.wantsLayer = true
    fx.layer?.cornerRadius = 14
    fx.layer?.masksToBounds = true
    fx.autoresizingMask = [.width, .height]
    panel.contentView = fx
    DebugFlags.conceal(panel)
    return (panel, fx)
}

/// Top-center bar (contract §7): listening partials, text input (double-tap ⌘),
/// a status line while working, and the answer (auto-dismiss; hover pauses;
/// click or Esc dismisses). Plain material; Phase 8 restyles it.
final class TopBar: NSObject, NSTextFieldDelegate, NSWindowDelegate {
    enum Mode: Equatable { case hidden, listening, input, status, answer }

    var onSubmit: ((String) -> Void)?
    var onCancelInput: (() -> Void)?
    /// Our text field became key (true) or stopped being key (false).
    var onInputKeyChange: ((Bool) -> Void)?
    /// "Show details" was clicked: open the panel.
    var onShowDetails: (() -> Void)?

    private(set) var mode: Mode = .hidden
    private let width: CGFloat = 560
    private let panel: KeyablePanel
    private let fx: HoverEffectView
    private let caption = makeLabel("", size: 11, weight: .semibold, color: .secondaryLabelColor, wraps: false)
    private let body = makeLabel("", size: 15, weight: .regular)
    private let field = NSTextField()
    private let level = NSLevelIndicator()
    private var details: NSButton!
    private var dismissTimer: Timer?
    private var hovering = false
    private var answerSeconds: TimeInterval = 8

    override init() {
        (panel, fx) = makeTransientPanel(size: NSSize(width: 560, height: 64))
        super.init()
        panel.delegate = self
        body.maximumNumberOfLines = 12
        body.lineBreakMode = .byWordWrapping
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
        level.levelIndicatorStyle = .continuousCapacity
        level.minValue = 0
        level.maxValue = 1
        level.isHidden = true
        details = FirstClickButton(title: "Show details", target: self, action: #selector(showDetails))
        details.isBordered = false
        details.controlSize = .small
        details.attributedTitle = NSAttributedString(string: "Show details", attributes: [
            .font: NSFont.systemFont(ofSize: 11, weight: .medium), .foregroundColor: NSColor.linkColor])
        details.setAccessibilityLabel("Show details in Timmy's panel")
        details.sizeToFit()
        details.isHidden = true
        for v in [caption, body, field, level, details] as [NSView] {
            v.translatesAutoresizingMaskIntoConstraints = true
            fx.addSubview(v)
        }
        fx.onHover = { [weak self] inside in self?.hover(inside) }
        fx.onClick = { [weak self] in
            if self?.mode == .answer { self?.hide() }
        }
        fx.onDropped = { [weak self] in
            guard let self else { return }
            PopupPlacer.bar.dropped(self.panel)
            self.hover(NSMouseInRect(NSEvent.mouseLocation, self.panel.frame, false))
        }
        field.setAccessibilityLabel("Ask Timmy")
    }

    // MARK: modes

    func showListening(_ partial: String) {
        mode = .listening
        cancelDismiss()
        caption.stringValue = "LISTENING · press the voice key to send, Esc to discard"
        body.stringValue = partial.isEmpty ? "…" : partial
        body.textColor = partial.isEmpty ? .secondaryLabelColor : .labelColor
        level.isHidden = false
        layout(showField: false)
        panel.orderFrontRegardless()
    }

    func setLevel(_ v: Float) { level.doubleValue = Double(v) }

    func showInput() {
        mode = .input
        cancelDismiss()
        caption.stringValue = "ASK TIMMY · Return to send, Esc to cancel"
        field.stringValue = ""
        level.isHidden = true
        layout(showField: true)
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(field)
    }

    func showStatus(_ text: String, caption cap: String = "TIMMY") {
        guard mode != .input else { return }
        mode = .status
        cancelDismiss()
        caption.stringValue = cap
        body.stringValue = text
        body.textColor = .secondaryLabelColor
        level.isHidden = true
        layout(showField: false)
        panel.orderFrontRegardless()
    }

    func showAnswer(_ text: String, isError: Bool = false, seconds: TimeInterval? = nil) {
        let wasInput = mode == .input
        mode = .answer
        if wasInput { dropKey() }
        caption.stringValue = isError ? "TIMMY · PROBLEM" : "TIMMY"
        body.stringValue = text
        body.textColor = isError ? .systemRed : .labelColor
        level.isHidden = true
        layout(showField: false)
        panel.orderFrontRegardless()
        let words = Double(text.split(separator: " ").count)
        answerSeconds = seconds ?? min(25, max(6, 4 + words * 0.3))
        scheduleDismiss(answerSeconds)
    }

    func hide() {
        let wasInput = mode == .input
        mode = .hidden
        cancelDismiss()
        panel.orderOut(nil)
        if wasInput { onInputKeyChange?(false) }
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

    private func layout(showField: Bool) {
        let pad: CGFloat = 16
        let inner = width - 2 * pad
        caption.sizeToFit()
        let capH = max(14, caption.frame.height)
        var contentH: CGFloat
        if showField {
            contentH = 26
        } else {
            body.preferredMaxLayoutWidth = inner
            contentH = min(320, ceil(body.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: inner, height: 10_000)).height ?? 20))
        }
        let levelH: CGFloat = level.isHidden ? 0 : 8
        let height = pad + capH + 4 + contentH + (levelH > 0 ? 6 + levelH : 0) + pad - 2
        var y = height - pad + 2 - capH
        caption.frame = NSRect(x: pad, y: y, width: inner, height: capH)
        details.isHidden = !(mode == .status || mode == .answer)
        if !details.isHidden {
            let w = details.frame.width
            details.frame = NSRect(x: width - pad - w, y: y - 1, width: w, height: capH + 2)
            caption.frame.size.width = inner - w - 8
        }
        y -= 4 + contentH
        body.isHidden = showField
        field.isHidden = !showField
        if showField {
            field.frame = NSRect(x: pad, y: y, width: inner, height: contentH)
        } else {
            body.frame = NSRect(x: pad, y: y, width: inner, height: contentH)
        }
        if !level.isHidden {
            level.frame = NSRect(x: pad, y: pad - 6, width: 120, height: levelH)
        }
        let size = NSSize(width: width, height: height)
        if fx.dragging {      // the text changed mid-drag: stay in the user's hand
            let f = panel.frame
            panel.setFrame(NSRect(x: f.minX, y: f.maxY - height, width: width, height: height), display: true)
            return
        }
        // Stay on the display it's already on; a new pop-up or question opens where the pointer is.
        guard let screen = (panel.isVisible && mode != .input ? panel.screen : nil) ?? activeScreen() else { return }
        panel.setFrame(PopupPlacer.bar.frame(size: size, on: screen), display: true)
    }

    /// The bar's place while visible (cards keep clear of it).
    var frame: NSRect? { mode == .hidden ? nil : panel.frame }
    var debugFx: HoverEffectView { fx }

    @objc private func showDetails() {
        onShowDetails?()
        if mode == .answer { hide() }
    }

    // MARK: dismiss

    private func scheduleDismiss(_ s: TimeInterval) {
        cancelDismiss()
        guard !hovering else { return }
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
        if inside { cancelDismiss() } else { scheduleDismiss(3) }
    }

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
        if UserDefaults.standard.bool(forKey: "debugInput") { alog("debug: text input has \(field.stringValue.count) chars") }
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy sel: Selector) -> Bool {
        if sel == #selector(NSResponder.cancelOperation(_:)) {
            cancelInput()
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
        if mode == .input { cancelInput() }
    }
}
