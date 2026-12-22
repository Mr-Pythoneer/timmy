import AppKit
import TimmyLogic

/// Regular titled window, built in code.
func makeWindow(title: String, size: NSSize) -> NSWindow {
    let w = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: [.titled, .closable],
                     backing: .buffered, defer: true)
    w.title = title
    w.isReleasedWhenClosed = false
    // Open on the Space the user is on, even over a full-screen app.
    w.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
    w.center()
    return w
}

/// Center on the screen the user is looking at (the one under the mouse).
func centerOnActiveScreen(_ w: NSWindow) {
    guard let s = activeScreen() else { w.center(); return }
    let f = s.visibleFrame
    w.setFrameOrigin(NSPoint(x: round(f.midX - w.frame.width / 2), y: round(f.midY - w.frame.height / 2 + f.height / 8)))
}

/// Draw a window's content into a PNG (works when the window is on another Space).
func snapshotWindow(_ w: NSWindow, to path: String) {
    guard let v = w.contentView, let rep = v.bitmapImageRepForCachingDisplay(in: v.bounds) else { return }
    v.cacheDisplay(in: v.bounds, to: rep)
    if let data = rep.representation(using: .png, properties: [:]) {
        try? data.write(to: URL(fileURLWithPath: path))
        alog("debug: snapshot \(w.title) to \(path)")
    }
}

func vstack(_ views: [NSView], spacing: CGFloat = 8) -> NSStackView {
    let s = NSStackView(views: views)
    s.orientation = .vertical
    s.alignment = .leading
    s.spacing = spacing
    return s
}

func hstack(_ views: [NSView], spacing: CGFloat = 8) -> NSStackView {
    let s = NSStackView(views: views)
    s.orientation = .horizontal
    s.alignment = .centerY
    s.spacing = spacing
    return s
}

func sectionTitle(_ s: String) -> NSTextField { makeLabel(s, size: 13, weight: .semibold, wraps: false) }

/// Text describing how the F-keys on this Mac behave (`com.apple.keyboard.fnState`).
func fnKeyNote(voice: KeyCombo) -> String {
    let isF = (KeyCodes.name(for: voice.keyCode) ?? "").hasPrefix("f")
    var s: String
    switch AppSettings.fnKeysAreStandard {
    case .some(true):
        s = "Your F-keys act as standard function keys"
        s += isF ? ", so \(voice.symbol) works as it is." : "."
    case .some(false), .none:
        s = "Your F-keys control brightness, volume and so on"
        s += isF ? ", so hold fn too: fn \(voice.symbol). Or turn on “Use F1, F2, etc. keys as standard function keys” in System Settings › Keyboard › Keyboard Shortcuts › Function Keys." : "."
    }
    if voice.keyCode == KeyCodes.names["f5"] && voice.modifiers == [.cmd] {
        s += " Note: ⌘F5 also turns VoiceOver on and off. If you use ⌘F5 for Timmy, turn that shortcut off in System Settings › Keyboard › Keyboard Shortcuts › Accessibility."
    }
    return s
}

// MARK: - Onboarding

/// First-run window: each permission with live status and a button to its
/// System Settings pane, the hotkeys, and launch at login (contract §7).
final class OnboardingWindow: NSObject, NSWindowDelegate {
    private let window = makeWindow(title: "Welcome to Timmy", size: NSSize(width: 560, height: 620))
    private var statusLabels: [String: NSTextField] = [:]
    private var timer: Timer?
    private let settings: AppSettings
    private let hotkeys: () -> HotkeyConfig
    private let launchBox = NSButton(checkboxWithTitle: "Start Timmy when I log in", target: nil, action: nil)
    private let launchStatus = makeLabel("", size: 11, color: .secondaryLabelColor, wraps: false)
    private let hotkeyText = makeLabel("", size: 12)
    private let partsText = makeLabel("", size: 12)
    private let restart = NSButton(title: "Restart Timmy to use it", target: nil, action: nil)
    private var before: [String: Bool]?              // the two permissions that need a restart, when the window opened
    var onDone: (() -> Void)?

    static let rows: [(key: String, name: String, why: String, pane: String)] = [
        ("accessibility", "Accessibility", "Read and press buttons in apps; type and click for you.", "Privacy_Accessibility"),
        ("input_monitoring", "Input Monitoring", "Hear the hotkeys (Timmy only listens for its own keys and never records typing).", "Privacy_ListenEvent"),
        ("screen_recording", "Screen Recording", "See the screen when you ask about it. Screenshots stay on this Mac.", "Privacy_ScreenCapture"),
        ("microphone", "Microphone", "Hear spoken requests, only while you're talking to it. Audio is never saved.", "Privacy_Microphone"),
        ("calendars", "Calendars", "Tell you what's on your calendar when you ask.", "Privacy_Calendars"),
        ("automation", "Automation", "Script apps like Safari or Reminders. macOS asks per app the first time.", "Privacy_Automation"),
    ]

    init(settings: AppSettings, hotkeys: @escaping () -> HotkeyConfig) {
        self.settings = settings
        self.hotkeys = hotkeys
        super.init()
        window.delegate = self
        build()
    }

    private func build() {
        var views: [NSView] = []
        let intro = makeLabel("Timmy lives in the menu bar as a small dot. It runs on this Mac, and it asks before doing anything risky.",
                              size: 13)
        intro.preferredMaxLayoutWidth = 500
        views.append(intro)
        views.append(sectionTitle("Permissions"))
        for row in Self.rows {
            let name = makeLabel(row.name, size: 13, weight: .medium, wraps: false)
            let why = makeLabel(row.why, size: 11, color: .secondaryLabelColor)
            why.preferredMaxLayoutWidth = 300
            let status = makeLabel("…", size: 12, weight: .medium, wraps: false)
            statusLabels[row.key] = status
            let button = NSButton(title: "Open System Settings", target: self, action: #selector(openPane(_:)))
            button.identifier = NSUserInterfaceItemIdentifier(row.pane)
            button.bezelStyle = .push
            button.controlSize = .small
            let left = vstack([name, why], spacing: 2)
            left.widthAnchor.constraint(equalToConstant: 300).isActive = true
            let right = vstack([status, button], spacing: 4)
            right.alignment = .trailing
            views.append(hstack([left, right], spacing: 16))
        }
        let note = makeLabel("If Timmy isn't in a list yet, use the + button and pick ~/Applications/Timmy.app. "
                             + "Screen Recording and Input Monitoring take effect after Timmy restarts.", size: 11, color: .secondaryLabelColor)
        note.preferredMaxLayoutWidth = 500
        views.append(note)
        restart.target = self
        restart.action = #selector(restartNow)
        restart.bezelStyle = .push
        restart.controlSize = .small
        restart.isHidden = true
        views.append(restart)

        views.append(sectionTitle("Parts"))
        partsText.preferredMaxLayoutWidth = 500
        views.append(partsText)

        views.append(sectionTitle("Hotkeys"))
        hotkeyText.preferredMaxLayoutWidth = 500
        views.append(hotkeyText)

        views.append(sectionTitle("Start up"))
        launchBox.target = self
        launchBox.action = #selector(toggleLaunch)
        views.append(hstack([launchBox, launchStatus]))

        let done = NSButton(title: "Done", target: self, action: #selector(finish))
        done.bezelStyle = .push
        done.keyEquivalent = "\r"
        let spacer = NSView()
        let doneRow = hstack([spacer, done])
        doneRow.widthAnchor.constraint(equalToConstant: 488).isActive = true
        views.append(doneRow)

        let stack = vstack(views, spacing: 10)
        stack.edgeInsets = NSEdgeInsets(top: 20, left: 24, bottom: 20, right: 24)
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView()
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            stack.topAnchor.constraint(equalTo: content.topAnchor),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor),
        ])
        window.contentView = content
    }

    func show() {
        before = nil
        refresh()
        window.layoutIfNeeded()
        window.setContentSize(window.contentView?.fittingSize ?? NSSize(width: 560, height: 620))
        centerOnActiveScreen(window)
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refresh() }
        timer?.tolerance = 0.3
    }

    func snapshot(to path: String) { refresh(); snapshotWindow(window, to: path) }

    private func refresh() {
        let mic = Permissions.microphone, cal = CalendarService.status
        let values: [String: (String, Bool?)] = [
            "accessibility": Permissions.accessibility ? ("Allowed", true) : ("Not allowed", false),
            "input_monitoring": Permissions.inputMonitoring ? ("Allowed", true) : ("Not allowed", false),
            "screen_recording": Permissions.screenRecording ? ("Allowed", true) : ("Not allowed", false),
            "microphone": mic == "granted" ? ("Allowed", true)
                : mic == "not_determined" ? ("Asks on first use", nil) : ("Not allowed", false),
            "calendars": cal == "granted" ? ("Allowed", true)
                : cal == "not_determined" ? ("Asks on first use", nil) : ("Not allowed", false),
            "automation": ("Asked per app", nil),
        ]
        for (k, (text, ok)) in values {
            guard let l = statusLabels[k] else { continue }
            l.stringValue = (ok == true ? "✓ " : ok == false ? "✕ " : "") + text
            l.textColor = ok == true ? .systemGreen : ok == false ? .systemOrange : .secondaryLabelColor
        }
        let now = ["input": Permissions.inputMonitoring, "screen": Permissions.screenRecording]
        if before == nil { before = now }
        let hide = !now.contains { $0.value && before?[$0.key] == false }
        let parts = SetupParts.text(SetupParts.check(coreDir: settings.coreDir))
        if restart.isHidden != hide || partsText.stringValue != parts {
            restart.isHidden = hide
            partsText.stringValue = parts
            if window.isVisible, let v = window.contentView { window.setContentSize(v.fittingSize) }
        }
        let c = hotkeys()
        let text: String
        switch c.text {
        case .doubleTapCmd: text = "double-tap ⌘"
        case .combo(let k): text = k.symbol
        }
        hotkeyText.stringValue = "Talk: \(c.voice.symbol) (press again to send, Esc to discard).  Type: \(text).  Stop everything: \(c.stop.symbol).\n"
            + fnKeyNote(voice: c.voice)
        launchBox.state = settings.launchAtLogin ? .on : .off
        launchStatus.stringValue = LoginItem.statusText
    }

    @objc private func openPane(_ sender: NSButton) {
        guard let pane = sender.identifier?.rawValue else { return }
        Permissions.openSettings(pane)
    }

    @objc private func toggleLaunch() {
        settings.launchAtLogin = launchBox.state == .on
        if let err = LoginItem.set(settings.launchAtLogin) { alog("launch at login: \(err)") }
        refresh()
    }

    /// macOS gives Screen Recording and Input Monitoring only to a freshly started program.
    @objc private func restartNow() {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = ["-c", "while kill -0 \(getpid()) 2>/dev/null; do sleep 0.2; done; exec /usr/bin/open -g \"$0\"", Bundle.main.bundlePath]
        do { try p.run() } catch { alog("restart: \(error)"); return }
        settings.onboardingDone = true
        NSApp.terminate(nil)
    }

    @objc private func finish() {
        settings.onboardingDone = true
        window.close()
    }

    func windowWillClose(_ notification: Notification) {
        timer?.invalidate()
        timer = nil
        settings.onboardingDone = true
        onDone?()
    }
}

// MARK: - Settings

final class SettingsWindow: NSObject, NSWindowDelegate {
    private let window = makeWindow(title: "Timmy Settings", size: NSSize(width: 520, height: 420))
    private let settings: AppSettings
    private let voicePopup = NSPopUpButton()
    private let voiceNote = makeLabel("", size: 11, color: .secondaryLabelColor)
    private let muteBox = NSButton(checkboxWithTitle: "Mute (show answers, don't speak them)", target: nil, action: nil)
    private let silentBox = NSButton(checkboxWithTitle: "Always silent (every voice request is sent muted)", target: nil, action: nil)
    private let holdPopup = NSPopUpButton()
    private let launchBox = NSButton(checkboxWithTitle: "Start Timmy when I log in", target: nil, action: nil)
    private let launchStatus = makeLabel("", size: 11, color: .secondaryLabelColor, wraps: false)
    private let coreField = NSTextField()
    private let otherKeys = makeLabel("", size: 11, color: .secondaryLabelColor)

    private let tabs = NSSegmentedControl(labels: ["General", "Default apps", "Phone"], trackingMode: .selectOne, target: nil, action: nil)
    private var general = NSStackView()
    let defaultApps = DefaultAppsView()
    let phone: PhoneView

    static let voiceChoices = ["cmd+f4", "ctrl+opt+space", "cmd+f5"]

    var onHotkeysChanged: (() -> Void)?
    var onShowOnboarding: (() -> Void)?
    var onMuteChanged: (() -> Void)?
    var hotkeys: () -> HotkeyConfig = { .defaults }

    init(settings: AppSettings) {
        self.settings = settings
        phone = PhoneView(settings: settings)
        super.init()
        window.delegate = self
        build()
    }

    private func build() {
        for c in Self.voiceChoices { voicePopup.addItem(withTitle: KeyCombo.parse(c)!.symbol + "   (\(c))") }
        for c in AnswerTiming.choices { holdPopup.addItem(withTitle: c.title) }
        holdPopup.target = self
        holdPopup.action = #selector(holdChanged)
        holdPopup.setAccessibilityLabel("How long answers stay on screen")
        voicePopup.target = self
        voicePopup.action = #selector(voiceChanged)
        voiceNote.preferredMaxLayoutWidth = 460
        otherKeys.preferredMaxLayoutWidth = 460
        muteBox.target = self; muteBox.action = #selector(muteChanged)
        silentBox.target = self; silentBox.action = #selector(silentChanged)
        launchBox.target = self; launchBox.action = #selector(launchChanged)
        coreField.isEditable = false
        coreField.isSelectable = true
        coreField.lineBreakMode = .byTruncatingMiddle
        coreField.widthAnchor.constraint(equalToConstant: 330).isActive = true
        let choose = NSButton(title: "Choose…", target: self, action: #selector(chooseCore))
        let onboarding = NSButton(title: "Show the welcome window again", target: self, action: #selector(showOnboarding))
        let showAllowed = NSButton(title: "Show", target: self, action: #selector(showAllowed))
        let forgetAllowed = NSButton(title: "Forget all", target: self, action: #selector(forgetAllowed))
        let allowedNote = makeLabel("Steps you ticked “Always allow this kind” for. Timmy doesn't ask again for these.",
                                    size: 11, color: .secondaryLabelColor)
        allowedNote.preferredMaxLayoutWidth = 460

        let views: [NSView] = [
            sectionTitle("Voice hotkey"),
            voicePopup, voiceNote, otherKeys,
            sectionTitle("Speech"),
            muteBox, silentBox,
            sectionTitle("Answers stay on screen"),
            holdPopup,
            sectionTitle("Start up"),
            hstack([launchBox, launchStatus]),
            sectionTitle("Always-allowed actions"),
            allowedNote,
            hstack([showAllowed, forgetAllowed]),
            sectionTitle("Core folder"),
            hstack([coreField, choose]),
            onboarding,
        ]
        general = vstack(views, spacing: 8)
        tabs.target = self
        tabs.action = #selector(tabChanged)
        tabs.selectedSegment = 0
        defaultApps.view.isHidden = true
        defaultApps.onResize = { [weak self] in self?.fit() }
        phone.view.isHidden = true
        phone.onResize = { [weak self] in self?.fit() }
        let stack = vstack([tabs, general, defaultApps.view, phone.view], spacing: 14)
        stack.edgeInsets = NSEdgeInsets(top: 20, left: 24, bottom: 20, right: 24)
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = NSView()
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            stack.topAnchor.constraint(equalTo: content.topAnchor),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor),
            content.widthAnchor.constraint(equalToConstant: 520),
        ])
        window.contentView = content
    }

    /// For automated checks: laid out and drawn on an invisible window, in both looks.
    func drawHidden(to path: String, done: @escaping () -> Void) {
        refresh()
        defaultApps.reload()
        fit()
        window.alphaValue = 0
        window.ignoresMouseEvents = true
        window.orderFrontRegardless()
        window.contentView?.wantsLayer = true
        func shoot(_ look: NSAppearance.Name, _ file: String, _ next: @escaping () -> Void) {
            window.appearance = NSAppearance(named: look)
            window.effectiveAppearance.performAsCurrentDrawingAppearance {
                window.contentView?.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [self] in snapshotWindow(window, to: file); next() }
        }
        shoot(.aqua, path) { shoot(.darkAqua, path.replacingOccurrences(of: ".png", with: "-dark.png")) { [self] in window.orderOut(nil); done() } }
    }

    /// Keep the top edge where it is while the window grows or shrinks.
    private func fit() {
        window.layoutIfNeeded()
        let size = window.contentView?.fittingSize ?? NSSize(width: 520, height: 420), top = window.frame.maxY
        window.setContentSize(size)
        if window.isVisible { window.setFrameTopLeftPoint(NSPoint(x: window.frame.minX, y: top)) }
    }

    @objc private func tabChanged() {
        general.isHidden = tabs.selectedSegment != 0
        defaultApps.view.isHidden = tabs.selectedSegment != 1
        phone.view.isHidden = tabs.selectedSegment != 2
        fit()
    }

    /// 0 = General, 1 = Default apps, 2 = Phone.
    func select(tab: Int) { tabs.selectedSegment = tab; tabChanged() }

    func windowWillClose(_ notification: Notification) {
        window.makeFirstResponder(nil)
        defaultApps.saveNames()
        phone.endCode()
    }

    func show() {
        refresh()
        if !window.isVisible { defaultApps.reload(); phone.reload() }
        fit()
        if !window.isVisible { centerOnActiveScreen(window) }
        NSApp.activate()
        window.makeKeyAndOrderFront(nil)
    }

    func snapshot(to path: String) { refresh(); snapshotWindow(window, to: path) }

    func refresh() {
        let c = hotkeys()
        let idx = Self.voiceChoices.firstIndex(where: { KeyCombo.parse($0) == c.voice })
        if let idx { voicePopup.selectItem(at: idx) } else {
            if voicePopup.numberOfItems == Self.voiceChoices.count { voicePopup.addItem(withTitle: c.voice.symbol + "   (from config.yaml)") }
            voicePopup.selectItem(at: voicePopup.numberOfItems - 1)
        }
        voiceNote.stringValue = fnKeyNote(voice: c.voice)
        let text: String
        switch c.text {
        case .doubleTapCmd: text = "double-tap ⌘ (within \(c.windowMs) ms)"
        case .combo(let k): text = k.symbol
        }
        otherKeys.stringValue = "Type to Timmy: \(text). Stop everything: \(c.stop.symbol). Change these in ~/.timmy/config.yaml under hotkeys:."
        muteBox.state = settings.mute ? .on : .off
        silentBox.state = settings.alwaysSilent ? .on : .off
        holdPopup.selectItem(at: AnswerTiming.choices.firstIndex { $0.factor == settings.answerHold } ?? 1)
        launchBox.state = settings.launchAtLogin ? .on : .off
        launchStatus.stringValue = LoginItem.statusText
        coreField.stringValue = settings.coreDir
    }

    @objc private func voiceChanged() {
        let i = voicePopup.indexOfSelectedItem
        guard i >= 0, i < Self.voiceChoices.count else { return }
        settings.setHotkeyOverride("voice", Self.voiceChoices[i])
        alog("settings: voice hotkey = \(Self.voiceChoices[i])")
        onHotkeysChanged?()
        refresh()
    }

    @objc private func muteChanged() {
        settings.mute = muteBox.state == .on
        onMuteChanged?()
    }

    @objc private func silentChanged() { settings.alwaysSilent = silentBox.state == .on }

    @objc private func holdChanged() {
        settings.answerHold = AnswerTiming.choices[max(0, holdPopup.indexOfSelectedItem)].factor
    }

    @objc private func launchChanged() {
        settings.launchAtLogin = launchBox.state == .on
        if let err = LoginItem.set(settings.launchAtLogin) { alog("launch at login: \(err)") }
        refresh()
    }

    @objc private func chooseCore() {
        let p = NSOpenPanel()
        p.canChooseDirectories = true
        p.canChooseFiles = false
        p.directoryURL = URL(fileURLWithPath: settings.coreDir)
        p.message = "Pick the core folder (the one with pyproject.toml)"
        if p.runModal() == .OK, let url = p.url {
            settings.coreDir = url.path
            alog("settings: core folder changed")
            refresh()
        }
    }

    @objc private func showOnboarding() { onShowOnboarding?() }

    @objc private func showAllowed() {
        CoreCLI.run(["allowed", "list"], coreDir: settings.coreDir) { [weak self] status, out in
            alog("settings: allowed list exit=\(status)")
            self?.showOutput(title: "Always-allowed actions", text: out.isEmpty ? "(none)" : out)
        }
    }

    @objc private func forgetAllowed() {
        let a = NSAlert()
        a.messageText = "Forget all always-allowed actions?"
        a.informativeText = "Timmy will ask again before each of those steps."
        a.addButton(withTitle: "Forget all")
        a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        CoreCLI.run(["allowed", "forget-all"], coreDir: settings.coreDir) { [weak self] status, out in
            alog("settings: allowed forget-all exit=\(status)")
            self?.showOutput(title: status == 0 ? "Forgotten" : "Couldn't forget them", text: out.isEmpty ? "Done." : out)
        }
    }

    private func showOutput(title: String, text: String) {
        let a = NSAlert()
        a.messageText = title
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 440, height: 200))
        scroll.hasVerticalScroller = true
        let tv = NSTextView(frame: scroll.bounds)
        tv.isEditable = false
        tv.font = .monospacedSystemFont(ofSize: 11, weight: .regular)
        tv.string = text
        tv.autoresizingMask = [.width]
        scroll.documentView = tv
        a.accessoryView = scroll
        a.beginSheetModal(for: window)
    }
}
