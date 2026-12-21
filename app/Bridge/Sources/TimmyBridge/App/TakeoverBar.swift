import AppKit
import TimmyLogic

/// "You have the browser … Hand back", above the panel's tabs, so it's there whichever tab is open.
/// (It used to be a plain button at the bottom of the Browser tab only, and the user couldn't find it.)
final class TakeoverBar: NSView {
    var onHandBack: (() -> Void)?
    private let text = makeLabel("", size: 12, weight: .medium)
    let button: HumanOnlyButton

    init() {
        button = HumanOnlyButton(title: "Hand back", target: nil, action: nil)
        super.init(frame: .zero)
        wantsLayer = true
        layer?.cornerRadius = 8
        layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.22).cgColor

        // Drawn by hand: a normal tinted button turns grey whenever Timmy isn't the active app, which is
        // always the case while the user is in the browser window.
        button.isBordered = false
        button.wantsLayer = true
        button.layer?.cornerRadius = 7
        button.layer?.backgroundColor = NSColor.systemBlue.cgColor
        button.attributedTitle = NSAttributedString(string: "Hand back", attributes: [
            .foregroundColor: NSColor.white, .font: NSFont.systemFont(ofSize: 13, weight: .semibold)])
        button.target = self
        button.action = #selector(pressed)
        button.keyEquivalent = ""
        button.onRejected = { why in alog("panel: ignored Hand back (\(why))") }
        button.toolTip = "Give the browser back to Timmy (needs a real click)"
        button.setAccessibilityLabel("Hand the browser back to Timmy")

        text.maximumNumberOfLines = 3
        text.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        for v in [text, button] as [NSView] {
            v.translatesAutoresizingMaskIntoConstraints = false
            addSubview(v)
        }
        let snug = heightAnchor.constraint(equalToConstant: 50)      // as low as the text allows, never stretched
        snug.priority = .defaultHigh
        NSLayoutConstraint.activate([
            snug,
            text.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 12),
            text.centerYAnchor.constraint(equalTo: centerYAnchor),
            text.topAnchor.constraint(greaterThanOrEqualTo: topAnchor, constant: 8),
            text.trailingAnchor.constraint(equalTo: button.leadingAnchor, constant: -12),
            button.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            button.centerYAnchor.constraint(equalTo: centerYAnchor),
            button.widthAnchor.constraint(equalToConstant: 104),
            button.heightAnchor.constraint(equalToConstant: 32),
            heightAnchor.constraint(greaterThanOrEqualToConstant: 50),
            heightAnchor.constraint(greaterThanOrEqualTo: text.heightAnchor, constant: 16),
        ])
        isHidden = true
    }

    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }

    func update(active: Bool, reason: String) {
        text.stringValue = "You have the browser. Finish there, then hand it back."
            + (reason.isEmpty ? "" : "\n" + EventText.clip(reason, 120))
        button.isEnabled = active
        button.alphaValue = active ? 1 : 0.5
        if isHidden && active { arm() }
        isHidden = !active
    }

    /// The button just appeared: ignore a click that was already on its way (HumanOnlyButton.armDelay).
    func arm() { button.shownAt = Date() }

    @objc private func pressed() {
        button.isEnabled = false
        button.alphaValue = 0.5
        onHandBack?()
    }
}
