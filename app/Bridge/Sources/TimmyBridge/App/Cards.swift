import AppKit
import TimmyLogic

/// Base for the confirmation and takeover cards: a non-activating panel under
/// the top bar with a vertical stack of rows and a button row.
class Card: NSObject {
    let panel: KeyablePanel
    let fx: PopupSurface
    let stack = NSStackView()
    let width: CGFloat = 440
    var onClosed: (() -> Void)?
    var humanButtons: [HumanOnlyButton] = []

    override init() {
        (panel, fx) = makeTransientPanel(size: NSSize(width: 440, height: 160))
        super.init()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 6
        stack.edgeInsets = NSEdgeInsets(top: 14, left: 16, bottom: 14, right: 16)
        stack.translatesAutoresizingMaskIntoConstraints = false
        fx.cornerRadius = 24
        fx.content.scrimStrength = 0.58
        fx.content.addSubview(stack)
        fx.humanDragOnly = true
        fx.onDropped = { [weak self] in if let self { PopupPlacer.card.dropped(self.panel) } }
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: fx.content.leadingAnchor),
            stack.topAnchor.constraint(equalTo: fx.content.topAnchor),
            stack.widthAnchor.constraint(equalToConstant: width),
        ])
    }

    func addRow(_ v: NSView) {
        stack.addArrangedSubview(v)
        if let l = v as? NSTextField { l.preferredMaxLayoutWidth = width - 32 }
    }

    func buttonRow(_ buttons: [NSButton], leading: NSView? = nil) -> NSView {
        let spacer = NSView()
        spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)
        let row = NSStackView(views: (leading.map { [$0] } ?? []) + [spacer] + buttons)
        row.orientation = .horizontal
        row.spacing = 8
        row.translatesAutoresizingMaskIntoConstraints = false
        row.widthAnchor.constraint(equalToConstant: width - 32).isActive = true
        return row
    }

    func button(_ title: String, primary: Bool = false, humanOnly: Bool = false, action: Selector) -> NSButton {
        let b: NSButton
        if humanOnly {
            let h = HumanOnlyButton(title: title, target: self, action: action)
            h.onRejected = { why in alog("card: ignored \(title) (\(why))") }
            humanButtons.append(h)
            b = h
        } else {
            b = FirstClickButton(title: title, target: self, action: action)
        }
        b.bezelStyle = .push
        b.controlSize = .large
        if primary { b.hasDestructiveAction = false; b.bezelColor = .controlAccentColor }
        return b
    }

    /// Size to content; place where the user last put cards (else where the bar goes), clear of the bar.
    func present(avoiding bar: NSRect?, offset: CGFloat = 0) {
        stack.layoutSubtreeIfNeeded()
        let h = ceil(stack.fittingSize.height)
        guard let screen = activeScreen() else { return }
        var f = PopupPlacer.card.frame(size: NSSize(width: width, height: h), on: screen, fallback: .bar)
        f = PopupSpot.avoid(f, bar: bar, visible: screen.visibleFrame)
        if f.minY - offset >= screen.visibleFrame.minY { f.origin.y -= offset }
        panel.setFrame(f, display: true)
        Popup.fadeIn(panel)
        let now = Date()
        for b in humanButtons { b.shownAt = now }
    }

    func close() {
        Popup.fadeOut(panel)
        onClosed?()
        onClosed = nil
    }
}

/// Confirmation card (contract §7, docs/ipc.md "Confirmation flow"). Never
/// answers by itself: no click before `timeout_s` means the core denies.
/// Tier 3 (`require_click`) is click-only by construction: the card never
/// becomes key, so no keystroke (and no voice) can press Allow.
final class ConfirmCard: Card {
    let confirmID: String
    /// (allow, remember). `remember` is only ever true with allow and a ticked "Always allow" box.
    var onAnswer: ((Bool, Bool) -> Void)?
    private var rememberBox: NSButton?
    private let countdown = makeLabel("", size: 11, weight: .medium, color: Look.soft, wraps: false)
    private var deadline: Date
    private var timer: Timer?
    private var allowButton: NSButton!
    private var denyButton: NSButton!

    init(data: JSONDict) {
        confirmID = data["confirm_id"] as? String ?? "?"
        let timeout = (data["timeout_s"] as? NSNumber)?.doubleValue ?? 20
        deadline = Date().addingTimeInterval(timeout)
        super.init()

        let tier = (data["tier"] as? NSNumber)?.intValue
        let requireClick = (data["require_click"] as? Bool) ?? false
        let alwaysAsk = (data["always_ask"] as? Bool) ?? false
        var head = "Timmy needs your OK"
        if let tier { head += " · Tier \(tier)" }
        addRow(makeLabel(head.uppercased(), size: 11, weight: .semibold, color: Look.soft, wraps: false))
        addPlain(data["plain"] as? String ?? "Allow this step?")

        if let tool = data["tool"] as? String {
            var detail = tool
            if let args = data["args"] as? JSONDict, !args.isEmpty {
                detail += "  " + args.keys.sorted().map { "\($0)=\(EventText.clip("\(args[$0] ?? "")", 60))" }.joined(separator: "  ")
            }
            let l = makeLabel(EventText.clip(detail, 300), size: 11, color: Look.soft)
            l.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
            addRow(l)
        }
        if let reason = data["reason"] as? String, !reason.isEmpty {
            addRow(makeLabel("Why: " + EventText.clip(reason, 240), size: 12, color: Look.soft))
        }
        if let source = data["source"] as? String, !source.isEmpty {
            addRow(makeLabel("⚠︎ This step follows content from \(EventText.clip(source, 120)), which Timmy doesn't trust. "
                             + "Only allow it if you asked for exactly this.", size: 12, weight: .medium, color: Look.warning))
        }
        if requireClick {
            addRow(makeLabel("Tier 3: this needs a click. Voice and keyboard can't approve it.", size: 12, color: Look.soft))
        } else if alwaysAsk {
            addRow(makeLabel("Timmy always asks before this kind of step.", size: 12, color: Look.soft))
        }
        denyButton = button("Deny", action: #selector(deny))
        allowButton = button("Allow", primary: true, humanOnly: true, action: #selector(allow))
        allowButton.keyEquivalent = ""
        denyButton.keyEquivalent = ""
        addRow(buttonRow([denyButton, allowButton], leading: countdown))
        // "Always allow this kind": only when the core says the rule can be remembered,
        // and never for Tier 3 or a step that follows untrusted content (the core refuses those anyway).
        let rememberable = (data["rememberable"] as? Bool) ?? false
        let untrusted = !((data["source"] as? String) ?? "").isEmpty
        if rememberable && !requireClick && !untrusted {
            let box = NSButton(checkboxWithTitle: "Always allow this kind", target: nil, action: nil)
            box.state = .off
            rememberBox = box
            addRow(box)
            let what = (data["reason"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (data["rule"] as? String ?? "this kind of step")
            addRow(makeLabel("Timmy won't ask again for: " + EventText.clip(what, 200), size: 11, color: Look.soft))
        }
        tick()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.tick() }
        timer?.tolerance = 0.2
        panel.setAccessibilityLabel("Timmy confirmation")
    }

    private func addPlain(_ plain: String) {
        let lines = plain.components(separatedBy: "\n").count
        if lines <= 6 && plain.count <= 400 {
            addRow(makeLabel(plain, size: 15, weight: .semibold))
            return
        }
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        let tv = NSTextView()
        tv.isEditable = false
        tv.isSelectable = true
        tv.drawsBackground = false
        tv.textContainerInset = .zero
        tv.textContainer?.lineFragmentPadding = 0
        tv.isVerticallyResizable = true
        tv.autoresizingMask = [.width]
        tv.textContainer?.widthTracksTextView = true
        tv.string = plain
        tv.font = .systemFont(ofSize: 13, weight: .medium)
        tv.textColor = .labelColor
        scroll.documentView = tv
        let w = width - 32
        tv.frame = NSRect(x: 0, y: 0, width: w, height: 10)
        tv.layoutManager?.ensureLayout(for: tv.textContainer!)
        let used = tv.layoutManager?.usedRect(for: tv.textContainer!).height ?? 200
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.widthAnchor.constraint(equalToConstant: w).isActive = true
        scroll.heightAnchor.constraint(equalToConstant: min(220, ceil(used) + 4)).isActive = true
        addRow(scroll)
        if used > 220 {
            addRow(makeLabel("This is long. Scroll to read all of it before you decide.", size: 11, weight: .medium, color: Look.warning))
        }
    }

    private func tick() {
        let left = Int(ceil(deadline.timeIntervalSinceNow))
        if left > 0 {
            countdown.stringValue = "Denies in \(left) s"
        } else {
            countdown.stringValue = "Timed out: denied"
            allowButton.isEnabled = false
            denyButton.isEnabled = false
            timer?.invalidate()
            // The core sends confirm_closed on timeout; close anyway if it doesn't.
            DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in self?.close() }
        }
    }

    @objc private func allow() { answer(true) }
    @objc private func deny() { answer(false) }

    private func answer(_ allow: Bool) {
        timer?.invalidate()
        timer = nil
        allowButton.isEnabled = false
        denyButton.isEnabled = false
        countdown.stringValue = allow ? "Allowed" : "Denied"
        rememberBox?.isEnabled = false
        onAnswer?(allow, allow && rememberBox?.state == .on)
    }

    override func close() {
        timer?.invalidate()
        timer = nil
        super.close()
    }
}

/// Takeover card: a page needs the user (login, CAPTCHA). "I'm done" hands back,
/// "Give up" cancels (`takeover_done {cancel:true}`).
final class TakeoverCard: Card {
    let takeoverID: String?
    var onDone: ((_ cancel: Bool) -> Void)?
    private var doneButton: NSButton!
    private var giveUpButton: NSButton!

    init(data: JSONDict) {
        takeoverID = data["takeover_id"] as? String
        super.init()
        addRow(makeLabel("TIMMY NEEDS YOU IN THE BROWSER", size: 11, weight: .semibold, color: Look.soft, wraps: false))
        addRow(makeLabel(data["reason"] as? String ?? "This page needs you.", size: 15, weight: .semibold))
        if let url = data["url"] as? String, !url.isEmpty {
            let l = makeLabel(EventText.clip(url, 120), size: 11, color: Look.soft)
            l.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
            addRow(l)
        }
        addRow(makeLabel("Do it in the browser window, then tell Timmy you're done.", size: 12, color: Look.soft))
        giveUpButton = button("Give up", action: #selector(giveUp))
        doneButton = button("I'm done", primary: true, humanOnly: true, action: #selector(done))
        addRow(buttonRow([giveUpButton, doneButton]))
    }

    @objc private func done() { finish(cancel: false) }
    @objc private func giveUp() { finish(cancel: true) }

    private func finish(cancel: Bool) {
        doneButton.isEnabled = false
        giveUpButton.isEnabled = false
        onDone?(cancel)
    }
}
