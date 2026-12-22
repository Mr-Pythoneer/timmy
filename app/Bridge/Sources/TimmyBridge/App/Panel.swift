import AppKit
import TimmyLogic

/// Test switch: `-debugOffscreen YES` makes Timmy's panels fully transparent and
/// click-through, so automated runs (fake core, snapshots) never show anything over
/// what the user is doing. (Moving them off-screen doesn't work: the window server
/// pulls titled windows back onto a display.) Snapshots still draw the content.
enum DebugFlags {
    static let offscreen = UserDefaults.standard.bool(forKey: "debugOffscreen")
    /// `-debugIsolated YES`: a hidden test copy that runs beside the installed app. It has its own log
    /// (`-debugLog`), and no hotkeys, bridge socket, login item or menu-bar dot.
    static let isolated = offscreen && AppPaths.coreSocketOverridden && UserDefaults.standard.bool(forKey: "debugIsolated")

    /// `-debugRecord FILE.mp4`: pop-ups draw for real, but behind the wallpaper, and are recorded there (Stage).
    static let staged = isolated && UserDefaults.standard.string(forKey: "debugRecord") != nil

    static func conceal(_ w: NSWindow) {
        guard offscreen else { return }
        if staged && w is KeyablePanel {
            w.level = Stage.level(1)
            w.ignoresMouseEvents = true
            return
        }
        w.alphaValue = 0
        w.ignoresMouseEvents = true
        w.hasShadow = false
    }
}

/// The panel window: floating, resizable, non-activating (contract §3). Its text
/// fields can become key without activating Timmy, so the user never leaves their app.
final class PanelWindow: NSPanel {
    var onEscape: (() -> Void)?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func cancelOperation(_ sender: Any?) { onEscape?() }

}

/// The panel (Phase 7 contract §3): header (request, elapsed, state, Stop) and
/// the Thinking / Browser / Chat / Log tabs. The model (timeline, chat history,
/// browser state) lives here and runs while the window is closed; the views are
/// built on first show. Nothing here polls or animates while the panel is closed.
final class TimmyPanel: NSObject, NSWindowDelegate {
    enum Tab: Int, CaseIterable {
        case thinking, browser, chat, log
        var title: String { ["Thinking", "Browser", "Chat", "Log"][rawValue] }
        static func named(_ s: String) -> Tab? { allCases.first { $0.title.lowercased() == s.lowercased() } }
    }

    // Wired by AppController.
    var onStop: (() -> Void)?
    var onSend: ((String) -> Void)?
    var onConfirmAnswer: ((_ id: String, _ allow: Bool) -> Void)?
    /// The panel became key (a text field has focus) or stopped being key.
    var onKeyChange: ((Bool) -> Void)?
    /// Opened or closed (AppController re-checks the idle disconnect).
    var onVisibilityChange: ((Bool) -> Void)?
    /// How many takeover cards are up (self-test).
    var debugCardCount: (() -> Int)?

    private let client: CoreClient
    private(set) var selected: Tab = .thinking

    // MARK: model
    private(set) var timeline = Timeline()
    private lazy var chat = ChatStore(path: AppPaths.chatHistory)
    private var dotState: DotState = .idle
    private var running = false
    /// Open confirmation asks seen as events (the Log tab's pending rows need their text).
    private var confirmAsks: [String: JSONDict] = [:]
    /// Open takeover questions (`takeover_request` without `takeover_closed`), oldest first.
    private var openTakeovers: [String] = []
    /// The browser window is the user's right now (takeover_start … takeover_end).
    private var takeoverActive = false
    private var takeoverInfo: JSONDict = [:]
    private var browserStatus: JSONDict = [:]
    private var browserStatusUnsupported = false
    private var framesUnsupported = false
    private var framesOn = false
    private var framesInFlight = false
    private var lastFrameURL = ""
    private let decoder = FrameDecoder()

    // MARK: views (built on first show)
    private var window: PanelWindow?
    private var requestLabel: NSTextField!
    private let takeoverBar = TakeoverBar()
    private var stateLabel: NSTextField!
    private var elapsedLabel: NSTextField!
    private var stopButton: NSButton!
    private var segments: NSSegmentedControl!
    private var tabView: NSTabView!
    private var thinkingTab: ThinkingTab!
    private var browserTab: BrowserTab!
    private var chatTab: ChatTab!
    private var logTab: LogTab!
    private var elapsedTimer: Timer?
    private var statusTimer: Timer?

    init(client: CoreClient) {
        self.client = client
        super.init()
        decoder.onImage = { [weak self] image, url in self?.frameDecoded(image, url: url) }
    }

    var isOpen: Bool { window?.isVisible ?? false }

    /// The browser is the user's and waits for a hand-back: what the small card needs to offer it
    /// while the panel is closed. nil when there is nothing to hand back.
    var pendingTakeover: JSONDict? {
        guard takeoverActive || !openTakeovers.isEmpty else { return nil }
        var d = takeoverInfo
        d["takeover_id"] = openTakeovers.last
        return d
    }

    /// The panel shows live core data (Browser or Log tab): keep the connection.
    var wantsConnection: Bool { isOpen && (selected == .browser || selected == .log) }

    // MARK: show / hide

    func toggle() { isOpen ? hide() : show(tab: nil) }

    func show(tab: Tab?) {
        let w = window ?? build()
        let wasOpen = w.isVisible
        if let tab { select(tab) }   // when already open, select() starts the new tab's work
        if !wasOpen {
            w.orderFrontRegardless()
            alog("panel open (\(selected.title))")
            takeoverBar.arm()
            onVisibilityChange?(true)
            refreshAll()
            tabBecameVisible()
        }
    }

    func hide() {
        guard let w = window, w.isVisible else { return }
        w.orderOut(nil)
        alog("panel closed")
        tabsHidden()
        browserTab.clearFrame()   // don't keep a decoded 1280 px frame in memory while closed
        onKeyChange?(false)
        onVisibilityChange?(false)
    }

    private func select(_ tab: Tab) {
        guard window != nil else { selected = tab; return }
        let old = selected
        selected = tab
        segments.selectedSegment = tab.rawValue
        tabView.selectTabViewItem(at: tab.rawValue)
        if old != tab && isOpen {
            tabHidden(old)
            tabBecameVisible()
        }
    }

    @objc private func segmentChanged(_ sender: NSSegmentedControl) {
        guard let t = Tab(rawValue: sender.selectedSegment) else { return }
        select(t)
    }

    // MARK: visible-tab work (subscriptions, polling)

    private func tabBecameVisible() {
        guard isOpen else { return }
        switch selected {
        case .thinking: thinkingTab.reload()
        case .browser:
            refreshBrowserStatus()
            reconcileFrames()
        case .chat: chatTab.focusLater()
        case .log:
            logTab.refreshAudit()
            pollStatus()
            statusTimer?.invalidate()
            statusTimer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.pollStatus() }
            statusTimer?.tolerance = 0.3
        }
        updateElapsedTimer()
    }

    private func tabHidden(_ tab: Tab) {
        switch tab {
        case .browser: reconcileFrames()
        case .log:
            statusTimer?.invalidate()
            statusTimer = nil
        default: break
        }
    }

    private func tabsHidden() {
        for t in Tab.allCases { tabHidden(t) }
        elapsedTimer?.invalidate()
        elapsedTimer = nil
    }

    // MARK: from AppController

    /// Our own request was sent.
    func requestStarted(_ text: String, modality: String, req: Int) {
        timeline.begin(request: text, modality: modality, req: req, origin: client.conn, now: uptime())
        record(ChatTurn(role: .you, text: text, modality: modality, ts: Date().timeIntervalSince1970))
        timelineChanged()
    }

    func requestRetried(req: Int) { timeline.rebind(req: req) }

    /// The `handle` reply for our request.
    func requestFinished(answer: String?, error: String?) {
        timeline.finish(answer: answer, error: error, now: uptime())
        if let error {
            record(ChatTurn(role: .timmy, text: error, ts: Date().timeIntervalSince1970, error: true))
        } else {
            record(ChatTurn(role: .timmy, text: (answer ?? "").isEmpty ? "Done." : answer!, ts: Date().timeIntervalSince1970))
        }
        timelineChanged()
    }

    func setState(_ s: DotState, running: Bool) {
        dotState = s
        self.running = running
        if window != nil { refreshHeader() }
        updateElapsedTimer()
    }

    func coreEvent(_ name: String, _ data: JSONDict, req: Int?, origin: Int?) {
        if name == "browser_frame" {
            guard framesOn, isOpen, selected == .browser else { return }   // a late frame after unsubscribing
            decoder.submit(data)
            return
        }
        timeline.feed(name, data: data, req: req, origin: origin, now: uptime())

        switch name {
        case "confirm" where data["confirm_id"] != nil:
            confirmAsks[data["confirm_id"] as! String] = data
        case "confirm_closed":
            if let id = data["confirm_id"] as? String { confirmAsks.removeValue(forKey: id) }
            if window != nil { logTab.confirmClosed(data["confirm_id"] as? String ?? "") }
        case "takeover_request":
            if let id = data["takeover_id"] as? String, !openTakeovers.contains(id) { openTakeovers.append(id) }
            takeoverInfo = data
        case "takeover_closed":
            openTakeovers.removeAll { $0 == (data["takeover_id"] as? String ?? "") }
        case "takeover_start":
            takeoverActive = true
            takeoverInfo = data
        case "takeover_end":
            takeoverActive = false
        case "browser_launched":
            browserStatus["open"] = true
            browserStatus["headless"] = data["headless"]
        case "browser_closed":
            browserStatus = ["open": false]
            takeoverActive = false
            if window != nil { browserTab.clearFrame() }
        case "page":
            browserStatus["url"] = data["url"]
            browserStatus["title"] = data["title"]
        case "shutdown":
            confirmAsks.removeAll()
            openTakeovers.removeAll()
            takeoverActive = false
        default:
            break
        }

        // Contract §3: open by itself on the Browser tab when a page needs the user.
        if name == "needs_user" || name == "takeover_request" || name == "takeover_start" {
            show(tab: .browser)
        }
        if ["page", "takeover_start", "takeover_end", "takeover_request", "takeover_closed", "browser_launched",
            "browser_closed"].contains(name) {
            if isOpen && selected == .browser { refreshBrowserStatus() }
            if window != nil { refreshBrowser() }
        }
        if Timeline.shows(name) { timelineChanged() }
    }

    func connectionChanged(_ up: Bool) {
        if !up {
            framesOn = false
            framesInFlight = false
            if window != nil { browserTab.setLive(false) }
        }
        if isOpen && selected == .browser {
            if up { refreshBrowserStatus() }
            reconcileFrames()
        }
        if window != nil { logTab.setConnected(up) }
    }

    // MARK: browser: frames subscription (contract §3: only while the tab is visible and the panel open)

    private func reconcileFrames() {
        let want = isOpen && selected == .browser && !framesUnsupported
        guard !framesInFlight, want != framesOn else { return }
        if !want && !client.connected { framesOn = false; return }
        framesInFlight = true
        client.call("frames", ["on": want], autoConnect: want, spawn: false) { [weak self] r in
            guard let self else { return }
            self.framesInFlight = false
            switch r {
            case .success(let res):
                self.framesOn = (res["on"] as? Bool) ?? want
                if let open = res["browser_open"] as? Bool { self.browserStatus["open"] = open }
                alog("frames \(self.framesOn ? "on" : "off")")
            case .failure(let e):
                self.framesOn = false
                if e.code == "unknown_method" {
                    self.framesUnsupported = true
                    alog("frames: the core doesn't know this method (needs a newer core)")
                } else if e.code != "unavailable" {
                    alog("frames: \(e.code)")
                }
            }
            if self.window != nil {
                self.browserTab.setLive(self.framesOn)
                self.refreshBrowser()
            }
            // The wish may have changed while the call was out. After a failure, wait for
            // the next connection or tab switch instead of retrying in a loop.
            if case .success = r { self.reconcileFrames() }
        }
    }

    private func frameDecoded(_ image: NSImage, url: String) {
        guard framesOn, isOpen, selected == .browser, window != nil else { return }
        browserTab.showFrame(image)
        if !url.isEmpty && url != lastFrameURL {
            lastFrameURL = url
            browserStatus["url"] = url
            refreshBrowser()
        }
    }

    private var statusInFlight = false
    private var statusAgain = false

    /// One `browser_status` at a time; a burst of events (takeover_request + start + page) asks once more at most.
    private func refreshBrowserStatus() {
        guard !browserStatusUnsupported else { refreshBrowser(); return }
        if statusInFlight { statusAgain = true; return }
        statusInFlight = true
        client.call("browser_status", nil, spawn: false) { [weak self] r in
            guard let self else { return }
            self.statusInFlight = false
            if self.statusAgain {
                self.statusAgain = false
                DispatchQueue.main.async { if self.isOpen && self.selected == .browser { self.refreshBrowserStatus() } }
            }
            switch r {
            case .success(let res):
                self.browserStatus = res
                if let t = res["takeover"] as? Bool {
                    self.takeoverActive = t
                    if t, (self.takeoverInfo["by"] as? String) != "user", let reason = res["takeover_reason"] as? String {
                        self.takeoverInfo["reason"] = reason
                    }
                }
            case .failure(let e):
                if e.code == "unknown_method" { self.browserStatusUnsupported = true }
            }
            if self.window != nil { self.refreshBrowser() }
        }
    }

    private func takeOver() {
        alog("panel: take over")
        client.call("take_over", ["reason": "You took over from Timmy's panel"], spawn: false) { [weak self] r in
            guard let self else { return }
            switch r {
            case .success(let res):
                if (res["taken"] as? Bool) == true {
                    self.takeoverActive = true
                    self.takeoverInfo = ["by": "user"]
                } else {
                    self.browserTab.setNote("No browser open, so there's nothing to take over.")
                }
            case .failure(let e):
                self.browserTab.setNote(e.code == "unknown_method"
                    ? "Taking over needs a newer Timmy core."
                    : "Couldn't take over (\(e.code)).")
            }
            self.refreshBrowser()
        }
    }

    private func handBack() {
        var p: JSONDict = [:]
        if let id = openTakeovers.last { p["takeover_id"] = id }
        alog("panel: hand back\(openTakeovers.isEmpty ? "" : " (takeover \(openTakeovers.last!))")")
        client.call("takeover_done", p, spawn: false) { [weak self] r in
            guard let self else { return }
            if case .failure(let e) = r {
                alog("takeover_done: \(e.code)")
                if e.code == "not_found" {
                    self.openTakeovers.removeAll()
                    self.takeoverActive = false
                } else {
                    self.browserTab.setNote("Couldn't hand back (\(e.code)).")
                }
            }
            self.refreshBrowserStatus()
        }
    }

    private func refreshBrowser() {
        guard window != nil else { return }
        let open = (browserStatus["open"] as? Bool) ?? false
        let yours = takeoverActive || !openTakeovers.isEmpty
        var note: String? = nil
        if framesUnsupported || browserStatusUnsupported {
            note = "The live view needs a newer Timmy core (this one doesn't know “frames”)."
        } else if !client.connected && !open {
            note = nil
        }
        browserTab.update(open: open || yours, status: browserStatus, takeover: yours, note: note)
        takeoverBar.update(active: yours, reason: takeoverInfo["reason"] as? String ?? "")
    }

    // MARK: log tab

    private func pollStatus() {
        guard isOpen, selected == .log else { return }
        client.call("status", nil, spawn: false) { [weak self] r in
            guard let self, self.isOpen, self.selected == .log else { return }
            switch r {
            case .success(let res): self.logTab.setStatus(res, asks: self.confirmAsks)
            case .failure(let e): self.logTab.setStatusError(e)
            }
        }
    }

    // MARK: chat

    private func record(_ turn: ChatTurn) {
        do {
            try chat.append(turn)
        } catch {
            alog("chat history: \(error)")
        }
        if window != nil { chatTab.show(chat.turns) }
    }

    // MARK: header

    private func timelineChanged() {
        guard window != nil else { return }
        refreshHeader()
        if isOpen && selected == .thinking { thinkingTab.setNeedsReload() }
    }

    private func refreshAll() {
        refreshHeader()
        thinkingTab.setNeedsReload()
        chatTab.show(chat.turns)
        refreshBrowser()
        logTab.setConnected(client.connected)
    }

    private func refreshHeader() {
        requestLabel.stringValue = timeline.request.isEmpty
            ? (timeline.isEmpty ? "Nothing yet. Press the voice key or double-tap ⌘ to ask Timmy." : "A request from another client")
            : "“\(EventText.clip(timeline.request, 200))”"
        requestLabel.textColor = timeline.request.isEmpty ? .secondaryLabelColor : .labelColor
        let color: NSColor
        switch dotState {
        case .needsYou: color = .systemOrange
        case .error: color = .systemRed
        case .idle: color = .tertiaryLabelColor
        default: color = .controlAccentColor
        }
        let s = NSMutableAttributedString(string: "● ", attributes: [.foregroundColor: color, .font: NSFont.systemFont(ofSize: 11)])
        s.append(NSAttributedString(string: dotState.label, attributes: [.foregroundColor: NSColor.secondaryLabelColor,
                                                                          .font: NSFont.systemFont(ofSize: 11, weight: .medium)]))
        stateLabel.attributedStringValue = s
        stateLabel.setAccessibilityLabel("Timmy is \(dotState.label)")
        let now = uptime()
        let live = timeline.running && (running || timeline.ours)
        if let el = live ? timeline.elapsed(now: now) : (timeline.startedAt.map { (timeline.finishedAt ?? timeline.lastActivity ?? $0) - $0 }) {
            elapsedLabel.stringValue = Timeline.duration(el) + (live ? "" : " · done")
        } else {
            elapsedLabel.stringValue = ""
        }
        stopButton.isEnabled = running || dotState != .idle
    }

    private func updateElapsedTimer() {
        let need = isOpen && running && timeline.running
        if need && elapsedTimer == nil {
            elapsedTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refreshHeader() }
            elapsedTimer?.tolerance = 0.3
        } else if !need, let t = elapsedTimer {
            t.invalidate()
            elapsedTimer = nil
            if window != nil { refreshHeader() }
        }
    }

    @objc private func stopPressed() { onStop?() }

    // MARK: window

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        hide()
        return false
    }

    func windowDidBecomeKey(_ notification: Notification) { onKeyChange?(true) }
    func windowDidResignKey(_ notification: Notification) { onKeyChange?(false) }

    private func build() -> PanelWindow {
        let w = PanelWindow(contentRect: NSRect(x: 0, y: 0, width: 560, height: 620),
                            styleMask: [.titled, .closable, .resizable, .nonactivatingPanel, .utilityWindow],
                            backing: .buffered, defer: true)
        w.title = "Timmy"
        w.isFloatingPanel = true
        w.level = .floating
        w.hidesOnDeactivate = false
        w.becomesKeyOnlyIfNeeded = true   // buttons and the live view don't take the keyboard; text fields do
        w.isReleasedWhenClosed = false
        w.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        w.minSize = NSSize(width: 420, height: 360)
        w.delegate = self
        w.onEscape = { [weak self] in self?.hide() }
        w.setAccessibilityLabel("Timmy panel")
        w.animationBehavior = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion ? .none : .utilityWindow

        // Default place: top right, under the menu bar. The autosaved frame wins after that.
        if let s = activeScreen() {
            let v = s.visibleFrame
            w.setFrame(NSRect(x: v.maxX - 580, y: v.maxY - 640, width: 560, height: 620), display: false)
        }
        if DebugFlags.offscreen {
            DebugFlags.conceal(w)   // and never save a test run's frame
        } else {
            w.setFrameAutosaveName("TimmyPanel")
        }

        let root = NSView()
        w.contentView = root

        requestLabel = makeLabel("", size: 14, weight: .semibold)
        requestLabel.maximumNumberOfLines = 2
        requestLabel.lineBreakMode = .byTruncatingTail
        requestLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        requestLabel.setAccessibilityLabel("Current request")
        stateLabel = makeLabel("", size: 11, wraps: false)
        elapsedLabel = makeLabel("", size: 11, color: .secondaryLabelColor, wraps: false)
        elapsedLabel.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        elapsedLabel.setAccessibilityLabel("Elapsed time")
        stopButton = FirstClickButton(title: "Stop", target: self, action: #selector(stopPressed))
        stopButton.bezelStyle = .push
        stopButton.setAccessibilityLabel("Stop Timmy")
        stopButton.toolTip = "Stop the running request (also stops speech and denies open questions)"

        segments = NSSegmentedControl(labels: Tab.allCases.map(\.title), trackingMode: .selectOne,
                                      target: self, action: #selector(segmentChanged(_:)))
        segments.selectedSegment = selected.rawValue
        segments.segmentDistribution = .fillEqually
        segments.setAccessibilityLabel("Panel tabs")

        thinkingTab = ThinkingTab(timeline: { [weak self] in self?.timeline ?? Timeline() },
                                  toggle: { [weak self] id in self?.timeline.toggle(id) },
                                  setCollapsed: { [weak self] id, c in self?.timeline.setCollapsed(id, c) })
        browserTab = BrowserTab()
        browserTab.onTakeOver = { [weak self] in self?.takeOver() }
        takeoverBar.onHandBack = { [weak self] in self?.handBack() }
        chatTab = ChatTab()
        chatTab.onSend = { [weak self] text in self?.onSend?(text) }
        chatTab.onClear = { [weak self] in
            guard let self else { return }
            do { try self.chat.clear() } catch { alog("chat history: \(error)") }
            self.chatTab.show(self.chat.turns)
            alog("chat history cleared")
            // The core remembers the last few turns too. If it isn't running, its file is all there is.
            self.client.call("forget", spawn: false) { r in
                if case .failure(let e) = r, e.code == "unavailable", !AppPaths.coreSocketOverridden {
                    try? FileManager.default.removeItem(atPath: Paths.timmy + "/state/session.json")
                } else if case .failure(let e) = r { alog("core kept its memory of the conversation: \(e)") }
            }
        }
        logTab = LogTab(client: client)
        logTab.onAnswer = { [weak self] id, allow in self?.onConfirmAnswer?(id, allow) }

        tabView = NSTabView()
        tabView.tabViewType = .noTabsNoBorder
        for (t, v) in zip(Tab.allCases, [thinkingTab.view, browserTab.view, chatTab.view, logTab.view] as [NSView]) {
            let item = NSTabViewItem(identifier: t.title)
            item.label = t.title
            item.view = v
            tabView.addTabViewItem(item)
        }
        tabView.selectTabViewItem(at: selected.rawValue)

        let meta = hstack([stateLabel, elapsedLabel], spacing: 10)
        let headerText = vstack([requestLabel, meta], spacing: 3)
        let header = hstack([headerText, stopButton], spacing: 10)
        header.alignment = .top
        let top = NSStackView(views: [header, takeoverBar, segments])      // a hidden bar takes no room
        top.orientation = .vertical
        top.setHuggingPriority(.required, for: .vertical)      // the tabs get the room, not the bar
        top.spacing = 10
        for v in [header, takeoverBar, segments] as [NSView] {
            v.widthAnchor.constraint(equalTo: top.widthAnchor).isActive = true
        }
        for v in [top, tabView] as [NSView] {
            v.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(v)
        }
        NSLayoutConstraint.activate([
            top.topAnchor.constraint(equalTo: root.topAnchor, constant: 10),
            top.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            top.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            tabView.topAnchor.constraint(equalTo: top.bottomAnchor, constant: 8),
            tabView.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            tabView.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            tabView.bottomAnchor.constraint(equalTo: root.bottomAnchor),
        ])
        window = w
        return w
    }

    // MARK: debug

    /// Draw the panel's content into a PNG (works off-screen).
    func snapshot(to path: String) {
        guard let w = window else { return }
        w.contentView?.layoutSubtreeIfNeeded()
        snapshotWindow(w, to: path)
    }

    func debugSelect(_ tab: Tab) { show(tab: tab) }
}

extension Timeline {
    /// Events that change what the Thinking tab or the header shows.
    static func shows(_ name: String) -> Bool { !ignored.contains(name) }
}

/// Decodes `browser_frame` JPEGs off the main thread. The newest frame wins:
/// while one decodes, later ones replace each other and only the last is decoded next.
final class FrameDecoder {
    var onImage: ((NSImage, String) -> Void)?
    private let queue = DispatchQueue(label: "timmy.frames", qos: .userInitiated)
    private let lock = NSLock()
    private var next: (String, String)?   // (base64, url)
    private var busy = false

    func submit(_ data: JSONDict) {
        guard let b64 = data["jpeg"] as? String else { return }
        lock.lock()
        next = (b64, data["url"] as? String ?? "")
        let start = !busy
        busy = true
        lock.unlock()
        if start { queue.async { self.drain() } }
    }

    private func drain() {
        while true {
            lock.lock()
            guard let (b64, url) = next else { busy = false; lock.unlock(); return }
            next = nil
            lock.unlock()
            guard let data = Data(base64Encoded: b64, options: .ignoreUnknownCharacters),
                  let src = CGImageSourceCreateWithData(data as CFData, nil),
                  let cg = CGImageSourceCreateImageAtIndex(src, 0, [kCGImageSourceShouldCacheImmediately: true] as CFDictionary)
            else { continue }
            let image = NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
            DispatchQueue.main.async { self.onImage?(image, url) }
        }
    }
}

// MARK: - self-test (`-debugSelfTest panel`, with tools/fake_core.py and -debugOffscreen YES)

extension TimmyPanel {
    /// Drives the panel the way a user would, but in-process, and logs `selftest:` lines
    /// to app.log. The fake core's own log shows what reached the core.
    func runSelfTest(done: @escaping () -> Void) {
        var steps: [(String, Double, () -> Void)] = []
        func step(_ name: String, after: Double = 1.5, _ body: @escaping () -> Void) { steps.append((name, after, body)) }
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }

        step("open on Browser during the takeover", after: 0.5) {
            self.show(tab: .browser)
        }
        step("hand back refuses non-human presses") {
            let b = self.takeoverBar.button
            check("Hand back is visible during a takeover", !b.isHidden && b.isEnabled)
            check("frames subscribed while Browser is visible", self.framesOn)
            var rejected: [String] = []
            b.onRejected = { why in rejected.append(why) }
            b.performClick(nil)
            _ = b.accessibilityPerformPress()
            if let ev = NSEvent.mouseEvent(with: .leftMouseDown, location: NSPoint(x: 5, y: 5), modifierFlags: [],
                                           timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: self.window?.windowNumber ?? 0,
                                           context: nil, eventNumber: 1, clickCount: 1, pressure: 1) {
                b.mouseDown(with: ev)
            }
            b.onRejected = { why in alog("panel: ignored Hand back (\(why))") }
            check("keyboard, AX and synthetic mouse presses were all refused (\(rejected.count)/3): \(rejected)", rejected.count == 3)
            check("the takeover is still open after them", !self.openTakeovers.isEmpty)
        }
        for t in Tab.allCases {
            step("hand back on \(t.title)", after: 0.4) {
                self.show(tab: t)
                self.window?.layoutIfNeeded()
                let b = self.takeoverBar.button
                let f = b.convert(b.bounds, to: nil)
                check("Hand back is on screen on the \(t.title) tab",
                      !b.isHiddenOrHasHiddenAncestor && b.isEnabled && f.width >= 100 && f.height >= 30
                          && (self.window?.contentView?.bounds.contains(f) ?? false))
                check("the bar is slim (\(Int(self.takeoverBar.frame.height)) pt) and the tab keeps its room (\(Int(self.tabView.frame.height)) pt)",
                      self.takeoverBar.frame.height <= 80 && self.tabView.frame.height >= 300)
                if t == .thinking, let dir = UserDefaults.standard.string(forKey: "debugPanelShots") {
                    self.snapshot(to: Paths.expand(dir) + "/selftest-handback-bar.png")
                }
            }
        }
        step("close the panel during a takeover", after: 0.4) { self.hide() }
        step("the card offers the hand-back while the panel is closed", after: 0.4) {
            check("a takeover card is up while the panel is closed", self.debugCardCount?() == 1)
            self.show(tab: .browser)
        }
        step("one hand-back at a time", after: 0.4) {
            check("the card is gone once the panel is open again", self.debugCardCount?() == 0)
        }
        step("hand back (the button's action, as after a real click)", after: 0.5) {
            self.handBack()
        }
        step("run resumes and finishes", after: 4) {
            check("takeover closed after hand back", self.openTakeovers.isEmpty && !self.takeoverActive)
            check("the run finished with a final", !self.timeline.running && self.timeline.entries.contains { $0.kind == .final })
            check("frames still on while Browser is visible", self.framesOn)
        }
        step("snapshot after hand back", after: 0.5) {
            if let dir = UserDefaults.standard.string(forKey: "debugPanelShots") {
                // Thinking with one tool entry expanded (full args, policy, output).
                if let e = self.timeline.entries.first(where: { $0.kind == .tool }) { self.timeline.setCollapsed(e.id, false) }
                self.show(tab: .thinking)
                self.thinkingTab.reload()
                self.snapshot(to: Paths.expand(dir) + "/selftest-thinking-expanded.png")
                self.show(tab: .browser)
                self.snapshot(to: Paths.expand(dir) + "/selftest-browser-after-handback.png")
            }
        }
        step("take over (user-initiated)", after: 0.5) {
            self.takeOver()
        }
        step("banner shows for a user takeover") {
            check("user takeover active, Hand back visible", self.takeoverActive && !self.takeoverBar.button.isHidden)
            if let dir = UserDefaults.standard.string(forKey: "debugPanelShots") {
                self.snapshot(to: Paths.expand(dir) + "/selftest-browser-user-takeover.png")
            }
            self.handBack()
        }
        step("user takeover ended") {
            check("user takeover ended after Hand back", !self.takeoverActive)
        }
        step("switch to Chat: frames off", after: 0.5) {
            self.show(tab: .chat)
        }
        step("frames off on Chat") {
            check("frames unsubscribed when the Browser tab is hidden", !self.framesOn)
            check("chat history has the request and the answer", self.chat.turns.count >= 2)
            self.show(tab: .log)
        }
        step("log tab polls", after: 3) {
            check("status poll timer runs on Log", self.statusTimer != nil)
            self.show(tab: .browser)
        }
        step("close the panel") {
            check("frames back on with Browser visible again", self.framesOn)
            self.hide()
        }
        step("closed: nothing runs") {
            check("frames off with the panel closed", !self.framesOn)
            check("no status poll with the panel closed", self.statusTimer == nil)
            check("no elapsed timer with the panel closed", self.elapsedTimer == nil)
        }

        func run(_ i: Int) {
            guard i < steps.count else { alog("selftest: done"); done(); return }
            DispatchQueue.main.asyncAfter(deadline: .now() + steps[i].1) {
                alog("selftest: step \(steps[i].0)")
                steps[i].2()
                run(i + 1)
            }
        }
        run(0)
    }

    /// `-debugSelfTest confirm` (fake core `--scenario confirm`): the Log tab's pending row.
    func runConfirmSelfTest(done: @escaping () -> Void) {
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }
        show(tab: .log)
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) {
            let rows = self.logTab.debugRows
            check("one pending confirmation row from status.pending", rows.count == 1)
            guard let row = rows.first, let allow = row.debugAllow else { done(); return }
            var rejected: [String] = []
            allow.onRejected = { rejected.append($0) }
            allow.performClick(nil)
            _ = allow.accessibilityPerformPress()
            check("Allow refused keyboard and AX presses (\(rejected.count)/2)", rejected.count == 2)
            if let dir = UserDefaults.standard.string(forKey: "debugPanelShots") {
                self.snapshot(to: Paths.expand(dir) + "/selftest-log-pending.png")
            }
            row.debugDeny()
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) {
                check("the row is gone after Deny (confirm_closed)", self.logTab.debugRows.isEmpty)
                check("the run finished", !self.timeline.running)
                self.show(tab: .thinking)
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                    if let dir = UserDefaults.standard.string(forKey: "debugPanelShots") {
                        self.snapshot(to: Paths.expand(dir) + "/selftest-thinking-after-deny.png")
                    }
                    self.hide()
                    alog("selftest: done")
                    done()
                }
            }
        }
    }
}
