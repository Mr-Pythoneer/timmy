import AppKit
import TimmyLogic

/// Dot left-click: a small popover with the event log of the current or last
/// run and a Stop button (contract §7). Phase 7 grows this into the full panel.
final class ActivityPanel: NSObject, NSPopoverDelegate {
    var onStop: (() -> Void)?
    private let popover = NSPopover()
    private let title = makeLabel("Timmy", size: 13, weight: .semibold, wraps: false)
    private let textView = NSTextView()
    private var stopButton: NSButton!
    private var lines: [String] = []

    var isShown: Bool { popover.isShown }

    override init() {
        super.init()
        let vc = NSViewController()
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 360, height: 240))
        vc.view = root

        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.borderType = .noBorder
        scroll.drawsBackground = false
        textView.isEditable = false
        textView.isSelectable = true
        textView.drawsBackground = false
        textView.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        textView.textColor = .labelColor
        textView.textContainerInset = NSSize(width: 2, height: 4)
        textView.isVerticallyResizable = true
        textView.autoresizingMask = [.width]
        textView.textContainer?.widthTracksTextView = true
        scroll.documentView = textView

        stopButton = FirstClickButton(title: "Stop", target: self, action: #selector(stop))
        stopButton.bezelStyle = .push
        let hint = makeLabel("Right-click the dot for settings", size: 10, color: .tertiaryLabelColor, wraps: false)

        for v in [title, scroll, stopButton, hint] as [NSView] {
            v.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(v)
        }
        NSLayoutConstraint.activate([
            title.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 12),
            title.topAnchor.constraint(equalTo: root.topAnchor, constant: 10),
            scroll.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 8),
            scroll.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -8),
            scroll.topAnchor.constraint(equalTo: title.bottomAnchor, constant: 6),
            scroll.bottomAnchor.constraint(equalTo: stopButton.topAnchor, constant: -8),
            stopButton.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -12),
            stopButton.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -10),
            hint.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 12),
            hint.centerYAnchor.constraint(equalTo: stopButton.centerYAnchor),
        ])
        popover.contentViewController = vc
        popover.contentSize = root.frame.size
        popover.behavior = .transient
        popover.delegate = self
    }

    func toggle(relativeTo button: NSView) {
        if popover.isShown { popover.performClose(nil); return }
        render()
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
    }

    func set(state: DotState, running: Bool, lines: [String]) {
        self.lines = lines
        title.stringValue = "Timmy · \(state.label)"
        stopButton.isEnabled = running || state != .idle
        if popover.isShown { render() }
    }

    private func render() {
        let text = lines.isEmpty ? "Nothing yet. Press the voice key or double-tap ⌘ to ask Timmy." : lines.joined(separator: "\n")
        textView.string = text
        textView.textColor = lines.isEmpty ? .secondaryLabelColor : .labelColor
        textView.scrollToEndOfDocument(nil)
    }

    @objc private func stop() { onStop?() }
}
