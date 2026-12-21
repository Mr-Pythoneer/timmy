import AppKit
import TimmyLogic

/// Base for the confirmation and takeover cards: a non-activating panel under
/// the top bar with a vertical stack of rows and a button row.
class Card: NSObject {
    let panel: KeyablePanel
    let fx: HoverEffectView
    let stack = NSStackView()
    let width: CGFloat = 440
    var onClosed: (() -> Void)?

    override init() {
        (panel, fx) = makeTransientPanel(size: NSSize(width: 440, height: 160))
        super.init()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 6
        stack.edgeInsets = NSEdgeInsets(top: 14, left: 16, bottom: 14, right: 16)
        stack.translatesAutoresizingMaskIntoConstraints = false
        fx.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: fx.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: fx.trailingAnchor),
            stack.topAnchor.constraint(equalTo: fx.topAnchor),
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

    func button(_ title: String, primary: Bool = false, action: Selector) -> NSButton {
        let b = FirstClickButton(title: title, target: self, action: action)
        b.bezelStyle = .push
        b.controlSize = .large
        if primary { b.hasDestructiveAction = false; b.bezelColor = .controlAccentColor }
        return b
    }

    /// Size to content and place under `belowY` (or under the menu bar), centered.
    func present(belowY: CGFloat?, offset: CGFloat = 0) {
        stack.layoutSubtreeIfNeeded()
        let h = ceil(stack.fittingSize.height)
        guard let screen = activeScreen() else { return }
        let top = (belowY.map { $0 - 10 } ?? transientTop(on: screen)) - offset
        panel.setFrame(NSRect(x: round(screen.frame.midX - width / 2), y: round(top - h), width: width, height: h), display: true)
        panel.orderFrontRegardless()
    }

    func close() {
        panel.orderOut(nil)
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
    var onAnswer: ((Bool) -> Void)?
    private let countdown = makeLabel("", size: 11, weight: .medium, color: .secondaryLabelColor, wraps: false)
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
        addRow(makeLabel(head.uppercased(), size: 11, weight: .semibold, color: .secondaryLabelColor, wraps: false))
        addRow(makeLabel(data["plain"] as? String ?? "Allow this step?", size: 15, weight: .semibold))

        if let tool = data["tool"] as? String {
            var detail = tool
            if let args = data["args"] as? JSONDict, !args.isEmpty {
                detail += "  " + args.keys.sorted().map { "\($0)=\(EventText.clip("\(args[$0] ?? "")", 60))" }.joined(separator: "  ")
            }
            let l = makeLabel(EventText.clip(detail, 300), size: 11, color: .secondaryLabelColor)
            l.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
            addRow(l)
        }
        if let reason = data["reason"] as? String, !reason.isEmpty {
            addRow(makeLabel("Why: " + EventText.clip(reason, 240), size: 12, color: .secondaryLabelColor))
        }
        if let source = data["source"] as? String, !source.isEmpty {
            addRow(makeLabel("⚠︎ This step follows content from \(EventText.clip(source, 120)), which Timmy doesn't trust. "
                             + "Only allow it if you asked for exactly this.", size: 12, weight: .medium, color: .systemOrange))
        }
        if requireClick {
            addRow(makeLabel("Tier 3: this needs a click. Voice and keyboard can't approve it.", size: 12, color: .secondaryLabelColor))
        } else if alwaysAsk {
            addRow(makeLabel("Timmy always asks before this kind of step.", size: 12, color: .secondaryLabelColor))
        }
        denyButton = button("Deny", action: #selector(deny))
        allowButton = button("Allow", primary: true, action: #selector(allow))
        allowButton.keyEquivalent = ""
        denyButton.keyEquivalent = ""
        addRow(buttonRow([denyButton, allowButton], leading: countdown))
        tick()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.tick() }
        timer?.tolerance = 0.2
        panel.setAccessibilityLabel("Timmy confirmation")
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
        allowButton.isEnabled = false
        denyButton.isEnabled = false
        countdown.stringValue = allow ? "Allowed" : "Denied"
        onAnswer?(allow)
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
        addRow(makeLabel("TIMMY NEEDS YOU IN THE BROWSER", size: 11, weight: .semibold, color: .secondaryLabelColor, wraps: false))
        addRow(makeLabel(data["reason"] as? String ?? "This page needs you.", size: 15, weight: .semibold))
        if let url = data["url"] as? String, !url.isEmpty {
            let l = makeLabel(EventText.clip(url, 120), size: 11, color: .secondaryLabelColor)
            l.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
            addRow(l)
        }
        addRow(makeLabel("Do it in the browser window, then tell Timmy you're done.", size: 12, color: .secondaryLabelColor))
        giveUpButton = button("Give up", action: #selector(giveUp))
        doneButton = button("I'm done", primary: true, action: #selector(done))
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
