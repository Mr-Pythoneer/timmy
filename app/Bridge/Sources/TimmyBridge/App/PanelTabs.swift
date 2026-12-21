import AppKit
import TimmyLogic

// The panel's four tabs (Phase 7 contract §3). Views only: the model and the
// core calls live in TimmyPanel.

private func scrollingTable(_ table: NSTableView) -> NSScrollView {
    let scroll = NSScrollView()
    scroll.documentView = table
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.borderType = .noBorder
    scroll.drawsBackground = false
    return scroll
}

private func pin(_ v: NSView, in root: NSView, insets: NSEdgeInsets = NSEdgeInsets(top: 0, left: 14, bottom: 12, right: 14)) {
    v.translatesAutoresizingMaskIntoConstraints = false
    root.addSubview(v)
    NSLayoutConstraint.activate([
        v.topAnchor.constraint(equalTo: root.topAnchor, constant: insets.top),
        v.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: insets.left),
        v.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -insets.right),
        v.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -insets.bottom),
    ])
}

/// A vertical stack whose children all take its full width.
private func fullWidthStack(_ views: [NSView], spacing: CGFloat) -> NSStackView {
    let s = NSStackView(views: views)
    s.orientation = .vertical
    s.alignment = .leading
    s.spacing = spacing
    for v in views {
        v.translatesAutoresizingMaskIntoConstraints = false
        v.widthAnchor.constraint(equalTo: s.widthAnchor).isActive = true
    }
    return s
}

private func copyToPasteboard(_ s: String) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(s, forType: .string)
}

// MARK: - Thinking

/// The live timeline: one row per entry, click to expand, search, copy.
final class ThinkingTab: NSObject, NSTableViewDataSource, NSTableViewDelegate, NSSearchFieldDelegate, NSMenuDelegate {
    let view = NSView()
    private let timeline: () -> Timeline
    private let toggle: (Int) -> Void
    private let setCollapsed: (Int, Bool) -> Void
    private let table = NSTableView()
    private let search = NSSearchField()
    private var scroll: NSScrollView!
    private var rows: [TimelineEntry] = []
    private var reloadPending = false
    private var heights: [Int: (CGFloat, String, CGFloat)] = [:]   // id → (width, version, height)
    private let measure = NSTextField(wrappingLabelWithString: "")

    init(timeline: @escaping () -> Timeline, toggle: @escaping (Int) -> Void, setCollapsed: @escaping (Int, Bool) -> Void) {
        self.timeline = timeline
        self.toggle = toggle
        self.setCollapsed = setCollapsed
        super.init()
        search.placeholderString = "Search this run"
        search.delegate = self
        search.sendsSearchStringImmediately = true
        search.setAccessibilityLabel("Search the timeline")
        let copy = FirstClickButton(title: "Copy run", target: self, action: #selector(copyRun))
        copy.bezelStyle = .push
        copy.controlSize = .small
        copy.toolTip = "Copy the whole run (or the entries matching the search) as text"
        copy.setAccessibilityLabel("Copy the run as text")
        let expand = FirstClickButton(title: "Expand all", target: self, action: #selector(expandAll(_:)))
        expand.bezelStyle = .push
        expand.controlSize = .small
        expand.setAccessibilityLabel("Expand or collapse all entries")
        let bar = hstack([search, expand, copy], spacing: 6)
        search.setContentHuggingPriority(.defaultLow, for: .horizontal)

        let col = NSTableColumn(identifier: .init("entry"))
        col.resizingMask = .autoresizingMask
        table.addTableColumn(col)
        table.headerView = nil
        table.usesAlternatingRowBackgroundColors = false
        table.selectionHighlightStyle = .regular
        table.intercellSpacing = NSSize(width: 0, height: 2)
        table.columnAutoresizingStyle = .uniformColumnAutoresizingStyle
        table.dataSource = self
        table.delegate = self
        table.target = self
        table.action = #selector(rowClicked)
        table.setAccessibilityLabel("Timeline of the current run")
        let menu = NSMenu()
        menu.delegate = self
        table.menu = menu
        scroll = scrollingTable(table)
        scroll.contentView.postsBoundsChangedNotifications = false
        NotificationCenter.default.addObserver(self, selector: #selector(resized), name: NSView.frameDidChangeNotification, object: scroll.contentView)

        let stack = fullWidthStack([bar, scroll], spacing: 8)
        pin(stack, in: view)
        measure.font = .systemFont(ofSize: 12)
    }

    /// Coalesce bursts of events (tokens, frames of tool calls) into one reload.
    func setNeedsReload() {
        guard !reloadPending else { return }
        reloadPending = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { [weak self] in self?.reload() }
    }

    func reload() {
        reloadPending = false
        let atBottom = isScrolledToBottom
        rows = timeline().filtered(search.stringValue)
        table.reloadData()
        if atBottom, rows.count > 0 { table.scrollRowToVisible(rows.count - 1) }
    }

    private var isScrolledToBottom: Bool {
        guard let doc = scroll.documentView else { return true }
        let visible = scroll.contentView.bounds
        return visible.maxY >= doc.frame.height - 30 || doc.frame.height <= visible.height
    }

    @objc private func resized() {
        heights.removeAll()
        table.noteHeightOfRows(withIndexesChanged: IndexSet(integersIn: 0..<rows.count))
    }

    func controlTextDidChange(_ obj: Notification) { reload() }

    // MARK: rows

    func numberOfRows(in tableView: NSTableView) -> Int { rows.count }

    private func text(for e: TimelineEntry) -> NSAttributedString {
        let s = NSMutableAttributedString()
        let small = NSFont.systemFont(ofSize: 11)
        let start = timeline().startedAt ?? e.at
        s.append(NSAttributedString(string: Timeline.offset(e.at - start) + "  ",
                                    attributes: [.font: NSFont.monospacedDigitSystemFont(ofSize: 10, weight: .regular),
                                                 .foregroundColor: NSColor.tertiaryLabelColor]))
        let (glyph, gcolor): (String, NSColor) = {
            if let ok = e.ok { return ok ? ("✓ ", .systemGreen) : ("✗ ", .systemRed) }
            if e.warning { return ("⚠︎ ", .systemOrange) }
            if e.pending { return ("… ", .secondaryLabelColor) }
            return (e.collapsed ? "▸ " : "▾ ", .tertiaryLabelColor)
        }()
        s.append(NSAttributedString(string: glyph, attributes: [.font: NSFont.systemFont(ofSize: 12, weight: .bold), .foregroundColor: gcolor]))
        let titleColor: NSColor = e.warning ? .systemOrange : (e.kind == .request ? .labelColor : .labelColor)
        let titleFont: NSFont = e.kind == .tool ? .monospacedSystemFont(ofSize: 12, weight: .medium) : .systemFont(ofSize: 12, weight: .semibold)
        s.append(NSAttributedString(string: e.title, attributes: [.font: titleFont, .foregroundColor: titleColor]))
        if let tier = e.tier {
            let c: NSColor = tier >= 3 ? .systemRed : (tier == 2 ? .systemBlue : .secondaryLabelColor)
            s.append(NSAttributedString(string: "  "))
            s.append(NSAttributedString(string: " Tier \(tier) ", attributes: [
                .font: NSFont.systemFont(ofSize: 10, weight: .semibold), .foregroundColor: c,
                .backgroundColor: c.withAlphaComponent(0.15)]))
        }
        if let d = e.duration {
            s.append(NSAttributedString(string: "  " + Timeline.duration(d),
                                        attributes: [.font: small, .foregroundColor: NSColor.secondaryLabelColor]))
        }
        if !e.summary.isEmpty {
            s.append(NSAttributedString(string: "\n" + e.summary, attributes: [
                .font: NSFont.systemFont(ofSize: 11.5),
                .foregroundColor: e.warning ? NSColor.systemOrange : NSColor.secondaryLabelColor]))
        }
        if !e.collapsed && !e.detail.isEmpty {
            s.append(NSAttributedString(string: "\n" + e.detail, attributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 10.5, weight: .regular),
                .foregroundColor: NSColor.labelColor]))
        }
        let p = NSMutableParagraphStyle()
        p.lineBreakMode = .byWordWrapping
        p.paragraphSpacing = 2
        s.addAttribute(.paragraphStyle, value: p, range: NSRange(location: 0, length: s.length))
        return s
    }

    private func version(_ e: TimelineEntry) -> String {
        "\(e.collapsed)|\(e.ok.map(String.init) ?? "-")|\(e.tier ?? -1)|\(e.duration ?? -1)|\(e.title.count)|\(e.summary.count)|\(e.detail.count)"
    }

    func tableView(_ tableView: NSTableView, heightOfRow row: Int) -> CGFloat {
        guard row < rows.count else { return 20 }
        let e = rows[row]
        // The cell's text field is inset 6 pt on each side of the column.
        let width = max(100, (tableView.tableColumns.first?.width ?? tableView.bounds.width) - 12)
        let v = version(e)
        if let h = heights[e.id], h.0 == width, h.1 == v { return h.2 }
        measure.attributedStringValue = text(for: e)
        let h = ceil(measure.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 100_000)).height ?? 18) + 8
        heights[e.id] = (width, v, h)
        return h
    }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        let id = NSUserInterfaceItemIdentifier("entryCell")
        let cell: NSTableCellView
        if let c = tableView.makeView(withIdentifier: id, owner: self) as? NSTableCellView {
            cell = c
        } else {
            cell = NSTableCellView()
            cell.identifier = id
            let tf = NSTextField(wrappingLabelWithString: "")
            tf.isSelectable = false
            tf.translatesAutoresizingMaskIntoConstraints = false
            cell.addSubview(tf)
            cell.textField = tf
            NSLayoutConstraint.activate([
                tf.leadingAnchor.constraint(equalTo: cell.leadingAnchor, constant: 6),
                tf.trailingAnchor.constraint(equalTo: cell.trailingAnchor, constant: -6),
                tf.topAnchor.constraint(equalTo: cell.topAnchor, constant: 4),
            ])
        }
        let e = rows[row]
        cell.textField?.attributedStringValue = text(for: e)
        cell.setAccessibilityLabel(e.title + (e.summary.isEmpty ? "" : ". " + e.summary))
        cell.setAccessibilityHelp(e.collapsed ? "Click to show details" : "Click to hide details")
        return cell
    }

    @objc private func rowClicked() {
        let r = table.clickedRow
        guard r >= 0, r < rows.count else { return }
        toggle(rows[r].id)
        rows = timeline().filtered(search.stringValue)
        table.reloadData(forRowIndexes: [r], columnIndexes: [0])
        table.noteHeightOfRows(withIndexesChanged: [r])
    }

    @objc private func expandAll(_ sender: NSButton) {
        let all = timeline().entries
        let expand = all.contains { $0.collapsed }
        for e in all { setCollapsed(e.id, !expand) }
        sender.title = expand ? "Collapse all" : "Expand all"
        reload()
    }

    @objc private func copyRun() {
        let t = timeline()
        copyToPasteboard(t.asText(entries: search.stringValue.isEmpty ? nil : rows))
        alog("panel: copied the run (\(rows.count) entries)")
    }

    // MARK: context menu

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let r = table.clickedRow
        if r >= 0, r < rows.count {
            let i = NSMenuItem(title: "Copy Entry", action: #selector(copyEntry(_:)), keyEquivalent: "")
            i.target = self
            i.tag = r
            menu.addItem(i)
        }
        let all = NSMenuItem(title: "Copy Run", action: #selector(copyRun), keyEquivalent: "")
        all.target = self
        menu.addItem(all)
    }

    @objc private func copyEntry(_ sender: NSMenuItem) {
        guard sender.tag < rows.count else { return }
        copyToPasteboard(timeline().text(of: rows[sender.tag]))
    }
}

// MARK: - Browser

/// The live view of Timmy's browser (view-only: no input is ever forwarded, contract §1).
final class BrowserTab: NSObject {
    let view = NSView()
    var onTakeOver: (() -> Void)?
    var onHandBack: (() -> Void)?

    private let image = FrameView()
    private let placeholder = makeLabel("No browser open. It starts when Timmy needs the web.", size: 13, color: .secondaryLabelColor)
    private let address = NSTextField(labelWithString: "")
    private let pageTitle = makeLabel("", size: 12, weight: .semibold, wraps: false)
    private let liveBadge = makeLabel("", size: 10, weight: .semibold, color: .secondaryLabelColor, wraps: false)
    private let tabsLabel = makeLabel("", size: 11, color: .secondaryLabelColor)
    private let banner = NSView()
    private let bannerText = makeLabel("", size: 12, weight: .medium)
    private let noteLabel = makeLabel("", size: 11, color: .secondaryLabelColor)
    private var takeOverButton: NSButton!
    private var handBackButton: HumanOnlyButton!
    private var hasFrame = false

    override init() {
        super.init()
        image.setAccessibilityLabel("Live view of Timmy's browser (view only)")
        image.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
        image.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        image.setContentHuggingPriority(.defaultLow, for: .vertical)

        address.isSelectable = true
        address.isEditable = false
        address.isBezeled = true
        address.bezelStyle = .roundedBezel
        address.drawsBackground = true
        address.backgroundColor = .controlBackgroundColor
        address.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        address.lineBreakMode = .byTruncatingMiddle
        address.cell?.isScrollable = false
        address.setAccessibilityLabel("Address (read only)")
        address.placeholderString = "No page"
        address.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        pageTitle.lineBreakMode = .byTruncatingTail
        pageTitle.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        pageTitle.setAccessibilityLabel("Page title")
        tabsLabel.maximumNumberOfLines = 4
        tabsLabel.setAccessibilityLabel("Browser tabs")

        banner.wantsLayer = true
        banner.layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.18).cgColor
        banner.layer?.cornerRadius = 6
        bannerText.translatesAutoresizingMaskIntoConstraints = false
        banner.addSubview(bannerText)
        NSLayoutConstraint.activate([
            bannerText.leadingAnchor.constraint(equalTo: banner.leadingAnchor, constant: 10),
            bannerText.trailingAnchor.constraint(equalTo: banner.trailingAnchor, constant: -10),
            bannerText.topAnchor.constraint(equalTo: banner.topAnchor, constant: 7),
            bannerText.bottomAnchor.constraint(equalTo: banner.bottomAnchor, constant: -7),
        ])
        banner.setAccessibilityElement(true)
        banner.setAccessibilityRole(.staticText)

        takeOverButton = FirstClickButton(title: "Take over", target: self, action: #selector(takeOver))
        takeOverButton.bezelStyle = .push
        takeOverButton.toolTip = "Bring Timmy's browser window to the front and pause the agent until you hand back"
        takeOverButton.setAccessibilityLabel("Take over the browser")
        let hb = HumanOnlyButton(title: "Hand back", target: self, action: #selector(handBack))
        hb.bezelStyle = .push
        hb.bezelColor = .controlAccentColor
        hb.keyEquivalent = ""
        hb.onRejected = { why in alog("panel: ignored Hand back (\(why))") }
        hb.toolTip = "Give the browser back to Timmy (needs a real click)"
        hb.setAccessibilityLabel("Hand the browser back to Timmy")
        handBackButton = hb

        let titleRow = hstack([pageTitle, liveBadge], spacing: 8)
        let buttons = hstack([noteLabel, NSView(), takeOverButton, handBackButton], spacing: 8)
        noteLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let stack = fullWidthStack([banner, address, titleRow, image, placeholder, tabsLabel, buttons], spacing: 6)
        stack.setHuggingPriority(.defaultLow, for: .vertical)
        pin(stack, in: view)
        image.heightAnchor.constraint(greaterThanOrEqualToConstant: 160).isActive = true
        update(open: false, status: [:], takeover: false, takeoverReason: "", questionOpen: false, note: nil)
    }

    func update(open: Bool, status: JSONDict, takeover: Bool, takeoverReason: String, questionOpen: Bool, note: String?) {
        let url = status["url"] as? String ?? ""
        address.stringValue = url
        address.toolTip = url.isEmpty ? nil : url
        pageTitle.stringValue = (status["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (open ? "Untitled page" : "")
        if let tabs = status["tabs"] as? [JSONDict], tabs.count > 1 {
            tabsLabel.stringValue = "Tabs: " + tabs.prefix(6).map { t in
                let title = (t["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? (t["url"] as? String ?? "?")
                return ((t["active"] as? Bool) == true ? "● " : "○ ") + EventText.clip(title, 50)
            }.joined(separator: "   ") + (tabs.count > 6 ? "   +\(tabs.count - 6)" : "")
            tabsLabel.isHidden = false
        } else {
            tabsLabel.isHidden = true
        }
        if (status["headless"] as? Bool) == true && open { liveBadge.stringValue = "HIDDEN WINDOW" }

        placeholder.isHidden = open || hasFrame
        image.isHidden = !(open || hasFrame)
        banner.isHidden = !takeover
        if takeover {
            bannerText.stringValue = "You have the browser: it's in front. Do what the page needs, then Hand back."
                + (takeoverReason.isEmpty ? "" : "\n" + EventText.clip(takeoverReason, 160))
            banner.setAccessibilityLabel(bannerText.stringValue)
        }
        let wasHidden = handBackButton.isHidden
        takeOverButton.isHidden = takeover
        takeOverButton.isEnabled = open
        handBackButton.isHidden = !takeover
        handBackButton.isEnabled = takeover
        if wasHidden && takeover { handBackButton.shownAt = Date() }   // armed after HumanOnlyButton.armDelay
        if let note { setNote(note) } else if noteLabel.stringValue.hasPrefix("The live view needs") { setNote("") }
    }

    func setNote(_ s: String) {
        noteLabel.stringValue = s
        noteLabel.isHidden = s.isEmpty
    }

    func setLive(_ live: Bool) {
        liveBadge.stringValue = live ? "LIVE" : ""
        liveBadge.textColor = live ? .systemRed : .secondaryLabelColor
        liveBadge.setAccessibilityLabel(live ? "Live view is on" : "Live view is off")
    }

    func showFrame(_ img: NSImage) {
        hasFrame = true
        image.image = img
        image.isHidden = false
        placeholder.isHidden = true
    }

    func clearFrame() {
        hasFrame = false
        image.image = nil
    }

    @objc private func takeOver() { onTakeOver?() }

    /// For the self-test (`-debugSelfTest panel`).
    var debugHandBack: HumanOnlyButton { handBackButton }
    var debugTakeOverButton: NSButton { takeOverButton }

    @objc private func handBack() {
        handBackButton.isEnabled = false
        onHandBack?()
    }
}

// MARK: - Chat

/// The conversation (text requests, voice transcripts, answers) and a text field.
final class ChatTab: NSObject, NSTextFieldDelegate {
    let view = NSView()
    var onSend: ((String) -> Void)?
    var onClear: (() -> Void)?
    private let textView = NSTextView()
    private let scroll = NSScrollView()
    private let field = NSTextField()
    private var shownCount = -1
    private let timeFormat: DateFormatter = {
        let f = DateFormatter()
        f.dateStyle = .none
        f.timeStyle = .short
        return f
    }()
    private let dayFormat: DateFormatter = {
        let f = DateFormatter()
        f.dateStyle = .medium
        f.timeStyle = .short
        f.doesRelativeDateFormatting = true
        return f
    }()

    override init() {
        super.init()
        textView.isEditable = false
        textView.isSelectable = true
        textView.drawsBackground = false
        textView.textContainerInset = NSSize(width: 4, height: 6)
        textView.isVerticallyResizable = true
        textView.autoresizingMask = [.width]
        textView.textContainer?.widthTracksTextView = true
        textView.setAccessibilityLabel("Conversation with Timmy")
        scroll.documentView = textView
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.borderType = .noBorder
        scroll.drawsBackground = false

        field.placeholderString = "Message Timmy… (Return sends)"
        field.font = .systemFont(ofSize: 13)
        field.bezelStyle = .roundedBezel
        field.delegate = self
        field.target = self
        field.action = #selector(send)
        field.cell?.isScrollable = true
        field.cell?.wraps = false
        field.setAccessibilityLabel("Message Timmy")
        let clear = FirstClickButton(title: "Clear", target: self, action: #selector(clear))
        clear.bezelStyle = .push
        clear.controlSize = .small
        clear.toolTip = "Forget the saved conversation (~/.timmy/state/chat.jsonl)"
        clear.setAccessibilityLabel("Clear the conversation history")
        let bottom = hstack([field, clear], spacing: 6)
        field.setContentHuggingPriority(.defaultLow, for: .horizontal)

        let stack = fullWidthStack([scroll, bottom], spacing: 8)
        pin(stack, in: view)
    }

    func show(_ turns: [ChatTurn]) {
        guard turns.count != shownCount || turns.isEmpty else { return }
        shownCount = turns.count
        let s = NSMutableAttributedString()
        if turns.isEmpty {
            s.append(NSAttributedString(string: "No messages yet. What you ask Timmy (typed or spoken) and the answers show up here.",
                                        attributes: [.font: NSFont.systemFont(ofSize: 12), .foregroundColor: NSColor.secondaryLabelColor]))
        }
        var lastDay: String?
        for t in turns {
            let date = Date(timeIntervalSince1970: t.ts)
            let day = DateFormatter.localizedString(from: date, dateStyle: .medium, timeStyle: .none)
            if day != lastDay {
                lastDay = day
                let p = NSMutableParagraphStyle()
                p.alignment = .center
                p.paragraphSpacingBefore = s.length == 0 ? 0 : 6
                s.append(NSAttributedString(string: day + "\n", attributes: [
                    .font: NSFont.systemFont(ofSize: 10, weight: .semibold), .foregroundColor: NSColor.tertiaryLabelColor,
                    .paragraphStyle: p]))
            }
            let who = t.role == .you ? "You" + (t.modality == "voice" ? " (voice)" : "") : "Timmy"
            let head = NSMutableParagraphStyle()
            head.paragraphSpacingBefore = 6
            s.append(NSAttributedString(string: "\(who)  ", attributes: [
                .font: NSFont.systemFont(ofSize: 11, weight: .semibold),
                .foregroundColor: t.role == .you ? NSColor.controlAccentColor : NSColor.labelColor, .paragraphStyle: head]))
            s.append(NSAttributedString(string: timeFormat.string(from: date) + "\n", attributes: [
                .font: NSFont.systemFont(ofSize: 10), .foregroundColor: NSColor.tertiaryLabelColor, .paragraphStyle: head]))
            s.append(NSAttributedString(string: t.text + "\n", attributes: [
                .font: NSFont.systemFont(ofSize: 13),
                .foregroundColor: (t.error ?? false) ? NSColor.systemRed : NSColor.labelColor]))
        }
        textView.textStorage?.setAttributedString(s)
        textView.scrollToEndOfDocument(nil)
    }

    /// Put the cursor in the field when the user opens the Chat tab. This makes the
    /// panel key without activating Timmy (non-activating panel), like the top bar.
    func focusLater() {
        DispatchQueue.main.async { [weak self] in
            guard let self, let w = self.field.window, w.isVisible, !DebugFlags.offscreen else { return }
            w.makeKey()
            w.makeFirstResponder(self.field)
        }
    }

    @objc private func send() {
        let text = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        field.stringValue = ""
        onSend?(text)
    }

    @objc private func clear() { onClear?() }

    /// `-debugInput YES`: log the field's length (never its text).
    func controlTextDidChange(_ obj: Notification) {
        if UserDefaults.standard.bool(forKey: "debugInput") { alog("debug: chat field has \(field.stringValue.count) chars") }
    }
}

// MARK: - Log

/// Audit tail, pending confirmations (Allow/Deny with the physical-click rule), models and memory.
final class LogTab: NSObject, NSTableViewDataSource, NSTableViewDelegate {
    let view = NSView()
    var onAnswer: ((String, Bool) -> Void)?
    private let client: CoreClient
    private let pendingBox = NSStackView()
    private let pendingTitle = sectionTitle("Waiting for you")
    private let modelsText = makeLabel("…", size: 11, color: .secondaryLabelColor)
    private let auditStatus = makeLabel("", size: 11, color: .secondaryLabelColor, wraps: false)
    private let kindPopup = NSPopUpButton()
    private let table = NSTableView()
    private var records: [JSONDict] = []
    private var pendingRows: [String: PendingRow] = [:]
    private var auditUnsupported = false

    init(client: CoreClient) {
        self.client = client
        super.init()
        pendingBox.orientation = .vertical
        pendingBox.alignment = .leading
        pendingBox.spacing = 6
        pendingBox.isHidden = true
        modelsText.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        modelsText.isSelectable = true
        modelsText.setAccessibilityLabel("Models and memory")

        kindPopup.addItem(withTitle: "All kinds")
        kindPopup.addItems(withTitles: AuditFormat.kinds)
        kindPopup.target = self
        kindPopup.action = #selector(refreshAudit)
        kindPopup.controlSize = .small
        kindPopup.setAccessibilityLabel("Filter the audit log by kind")
        let refresh = FirstClickButton(title: "Refresh", target: self, action: #selector(refreshAudit))
        refresh.bezelStyle = .push
        refresh.controlSize = .small
        refresh.setAccessibilityLabel("Refresh the audit log")
        let auditHead = hstack([sectionTitle("Audit log (today)"), auditStatus, NSView(), kindPopup, refresh], spacing: 6)
        auditStatus.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

        for (id, title, w) in [("time", "Time", 64.0), ("kind", "Kind", 84.0), ("what", "Details", 300.0)] {
            let c = NSTableColumn(identifier: .init(id))
            c.title = title
            c.width = w
            c.minWidth = id == "what" ? 120 : 50
            if id == "what" { c.resizingMask = .autoresizingMask }
            table.addTableColumn(c)
        }
        table.columnAutoresizingStyle = .lastColumnOnlyAutoresizingStyle
        table.usesAlternatingRowBackgroundColors = true
        table.rowHeight = 18
        table.dataSource = self
        table.delegate = self
        table.setAccessibilityLabel("Audit log, newest first")
        let menu = NSMenu()
        let copy = NSMenuItem(title: "Copy Record", action: #selector(copyRecord), keyEquivalent: "")
        copy.target = self
        menu.addItem(copy)
        table.menu = menu
        let scroll = scrollingTable(table)

        let modelsHead = sectionTitle("Models and memory")
        let stack = fullWidthStack([pendingTitle, pendingBox, modelsHead, modelsText, auditHead, scroll], spacing: 6)
        stack.setCustomSpacing(12, after: pendingBox)
        stack.setCustomSpacing(12, after: modelsText)
        pendingTitle.isHidden = true
        pin(stack, in: view)
        scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 120).isActive = true
    }

    func setConnected(_ up: Bool) {
        if !up { modelsText.stringValue = "Timmy's core isn't running. It starts when you ask something." }
    }

    // MARK: status (polled every 2 s while this tab is visible)

    func setStatus(_ status: JSONDict, asks: [String: JSONDict]) {
        modelsText.stringValue = StatusFormat.modelsAndMemory(status)
        let pending = (status["pending"] as? [JSONDict]) ?? []
        var seen = Set<String>()
        for p in pending {
            guard let id = p["id"] as? String else { continue }
            let kind = p["kind"] as? String ?? "confirm"
            seen.insert(id)
            let row: PendingRow
            if let r = pendingRows[id] {
                row = r
            } else {
                // Created once per question: re-creating it every poll would keep re-arming Allow.
                row = PendingRow(id: id, kind: kind, ask: asks[id] ?? [:])
                row.onAnswer = { [weak self] id, allow in self?.onAnswer?(id, allow) }
                pendingRows[id] = row
                pendingBox.addArrangedSubview(row.view)
                row.view.widthAnchor.constraint(equalTo: pendingBox.widthAnchor).isActive = true
                row.armed()
            }
            row.setExpires((p["expires_in_s"] as? NSNumber)?.doubleValue)
        }
        for (id, row) in pendingRows where !seen.contains(id) {
            row.view.removeFromSuperview()
            pendingRows.removeValue(forKey: id)
        }
        pendingBox.isHidden = pendingRows.isEmpty
        pendingTitle.isHidden = pendingRows.isEmpty
    }

    func setStatusError(_ e: CoreError) {
        modelsText.stringValue = e.code == "unavailable"
            ? "Timmy's core isn't running. It starts when you ask something."
            : "Couldn't read the core's status (\(e.code))."
    }

    /// For the self-test.
    var debugRows: [PendingRow] { Array(pendingRows.values) }

    func confirmClosed(_ id: String) {
        if let row = pendingRows.removeValue(forKey: id) { row.view.removeFromSuperview() }
        pendingBox.isHidden = pendingRows.isEmpty
        pendingTitle.isHidden = pendingRows.isEmpty
    }

    // MARK: audit

    @objc func refreshAudit() {
        guard !auditUnsupported else { return }
        var p: JSONDict = ["n": 200]
        if kindPopup.indexOfSelectedItem > 0, let k = kindPopup.titleOfSelectedItem { p["kinds"] = [k] }
        auditStatus.stringValue = "loading…"
        client.call("audit_tail", p, spawn: false) { [weak self] r in
            guard let self else { return }
            switch r {
            case .success(let res):
                self.records = AuditFormat.newestFirst((res["entries"] as? [JSONDict]) ?? [])
                self.auditStatus.stringValue = "\(self.records.count) records, newest first"
            case .failure(let e):
                self.records = []
                switch e.code {
                case "unknown_method":
                    self.auditUnsupported = true
                    self.auditStatus.stringValue = "needs a newer Timmy core"
                case "unavailable": self.auditStatus.stringValue = "core not running"
                default: self.auditStatus.stringValue = "couldn't read it (\(e.code))"
                }
            }
            self.table.reloadData()
        }
    }

    func numberOfRows(in tableView: NSTableView) -> Int { records.count }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        guard let col = tableColumn?.identifier.rawValue, row < records.count else { return nil }
        let id = NSUserInterfaceItemIdentifier("audit." + col)
        let tf: NSTextField
        if let v = tableView.makeView(withIdentifier: id, owner: self) as? NSTextField {
            tf = v
        } else {
            tf = NSTextField(labelWithString: "")
            tf.identifier = id
            tf.lineBreakMode = .byTruncatingTail
            tf.font = col == "what" ? .systemFont(ofSize: 11) : .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        }
        let rec = records[row]
        switch col {
        case "time": tf.stringValue = AuditFormat.time(rec)
        case "kind":
            let k = AuditFormat.kind(rec)
            tf.stringValue = k
            tf.textColor = k == "injection_flag" ? .systemOrange : (k == "error" ? .systemRed : .secondaryLabelColor)
        default:
            tf.stringValue = AuditFormat.summary(rec)
            tf.toolTip = AuditFormat.full(rec)
        }
        return tf
    }

    @objc private func copyRecord() {
        let r = table.clickedRow
        guard r >= 0, r < records.count else { return }
        copyToPasteboard(AuditFormat.full(records[r]))
    }
}

/// One pending question in the Log tab. Allow is a real-click-only button (same rule as the card).
final class PendingRow: NSObject {
    let id: String
    let kind: String
    let view = NSView()
    var onAnswer: ((String, Bool) -> Void)?
    private let expires = makeLabel("", size: 11, color: .secondaryLabelColor, wraps: false)
    private var allow: HumanOnlyButton?
    private var deny: NSButton?
    private var answered = false

    init(id: String, kind: String, ask: JSONDict) {
        self.id = id
        self.kind = kind
        super.init()
        view.wantsLayer = true
        view.layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.12).cgColor
        view.layer?.cornerRadius = 6
        let plain: String
        if kind == "takeover" {
            plain = "A page needs you in the browser. See the Browser tab."
        } else {
            var t = ask["plain"] as? String ?? "Timmy is waiting for your OK (id \(id))."
            if let tier = (ask["tier"] as? NSNumber)?.intValue { t = "Tier \(tier): " + t }
            plain = EventText.clip(t, 300)
        }
        let text = makeLabel(plain, size: 12, weight: .medium)
        text.maximumNumberOfLines = 4
        var views: [NSView] = [text]
        if let src = ask["source"] as? String, !src.isEmpty {
            views.append(makeLabel("⚠︎ Follows content from \(EventText.clip(src, 80)), which Timmy doesn't trust.",
                                   size: 11, color: .systemOrange))
        }
        var buttons: [NSView] = [expires, NSView()]
        if kind != "takeover" {
            let d = FirstClickButton(title: "Deny", target: self, action: #selector(denyPressed))
            d.bezelStyle = .push
            d.setAccessibilityLabel("Deny")
            let a = HumanOnlyButton(title: "Allow", target: self, action: #selector(allowPressed))
            a.bezelStyle = .push
            a.bezelColor = .controlAccentColor
            a.keyEquivalent = ""
            a.onRejected = { why in alog("panel: ignored Allow (\(why))") }
            a.setAccessibilityLabel("Allow (needs a real click)")
            buttons += [d, a]
            allow = a
            deny = d
        }
        views.append(hstack(buttons, spacing: 8))
        let stack = fullWidthStack(views, spacing: 4)
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 10),
            stack.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -10),
            stack.topAnchor.constraint(equalTo: view.topAnchor, constant: 8),
            stack.bottomAnchor.constraint(equalTo: view.bottomAnchor, constant: -8),
        ])
    }

    func armed() { allow?.shownAt = Date() }

    /// For the self-test.
    var debugAllow: HumanOnlyButton? { allow }
    func debugDeny() { denyPressed() }

    func setExpires(_ s: Double?) {
        guard !answered else { return }
        expires.stringValue = s.map { (kind == "takeover" ? "Times out in " : "Denies in ") + "\(max(0, Int($0))) s" } ?? ""
    }

    @objc private func allowPressed() { answer(true) }
    @objc private func denyPressed() { answer(false) }

    private func answer(_ yes: Bool) {
        answered = true
        allow?.isEnabled = false
        deny?.isEnabled = false
        expires.stringValue = yes ? "Allowed" : "Denied"
        onAnswer?(id, yes)
    }
}

/// The newest browser frame, drawn aspect-fit on a soft background. View-only: it
/// takes no clicks or keys (nothing is ever forwarded to the browser, contract §1).
final class FrameView: NSView {
    var image: NSImage? { didSet { needsDisplay = true } }

    override var isFlipped: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }
    override var intrinsicContentSize: NSSize { NSSize(width: NSView.noIntrinsicMetric, height: NSView.noIntrinsicMetric) }

    override func draw(_ dirtyRect: NSRect) {
        let r = bounds
        NSColor.black.withAlphaComponent(0.06).setFill()
        NSBezierPath(roundedRect: r, xRadius: 6, yRadius: 6).fill()
        guard let img = image, img.size.width > 0, img.size.height > 0 else { return }
        let scale = min(r.width / img.size.width, r.height / img.size.height)
        let size = NSSize(width: img.size.width * scale, height: img.size.height * scale)
        let dest = NSRect(x: r.midX - size.width / 2, y: r.midY - size.height / 2, width: size.width, height: size.height)
        img.draw(in: dest, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: [.interpolation: NSImageInterpolation.high])
    }
}
