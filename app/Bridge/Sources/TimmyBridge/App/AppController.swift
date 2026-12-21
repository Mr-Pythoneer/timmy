import AppKit
import TimmyLogic

/// The menu-bar side of Timmy: wires hotkeys, voice, the core client, the dot
/// and the transient UI together. Main thread only.
final class AppController: NSObject {
    let settings = AppSettings()
    private var sm = AgentStateMachine()
    private let client: CoreClient
    private let status = StatusItemController()
    private let bar = TopBar()
    private let activityPanel = ActivityPanel()
    private let hotkeys: HotkeyMonitor
    private var voice: VoiceCapturing?
    private var forcedDot: DotState?
    private var activity: [String] = []
    private var currentHandle: Int?
    private var streamed = ""
    private var confirmCards: [String: ConfirmCard] = [:]
    private var takeoverCards: [String: TakeoverCard] = [:]
    private var deadlineTimer: Timer?
    private var idleDisconnect: DispatchWorkItem?
    private lazy var onboarding = OnboardingWindow(settings: settings, hotkeys: { [weak self] in self?.hotkeys.config ?? .defaults })
    private lazy var settingsWindow: SettingsWindow = {
        let w = SettingsWindow(settings: settings)
        w.hotkeys = { [weak self] in self?.hotkeys.config ?? .defaults }
        w.onHotkeysChanged = { [weak self] in self?.reloadHotkeys() }
        w.onShowOnboarding = { [weak self] in self?.onboarding.show() }
        w.onMuteChanged = { [weak self] in self?.muteChanged() }
        return w
    }()

    static let idleDisconnectSeconds: TimeInterval = 30

    override init() {
        client = CoreClient(settings: settings)
        hotkeys = HotkeyMonitor(config: AppController.loadHotkeyConfig(AppSettings()))
        super.init()
    }

    // MARK: lifecycle

    func start() {
        status.onLeftClick = { [weak self] in self?.toggleActivity() }
        status.menuProvider = { [weak self] in self?.buildMenu() ?? NSMenu() }

        client.onEvent = { [weak self] name, data, req, origin in self?.coreEvent(name, data, req, origin) }
        client.onConnectionChange = { [weak self] up in self?.connectionChanged(up) }
        client.onSpawning = { [weak self] in
            alog("core not running; starting it")
            self?.bar.showStatus("Starting Timmy…")
        }

        bar.onSubmit = { [weak self] text in self?.send(text, modality: "text") }
        bar.onCancelInput = { alog("text input cancelled") }
        bar.onInputKeyChange = { [weak self] key in
            if self?.hotkeys.textFieldIsKey != key { alog("text input \(key ? "is key" : "no longer key")") }
            self?.hotkeys.textFieldIsKey = key
        }

        activityPanel.onStop = { [weak self] in self?.stopEverything(source: "activity panel") }

        hotkeys.onAction = { [weak self] a in self?.hotkey(a) }
        hotkeys.start()

        if let name = settings.debugDotState {
            if let s = DotState.named(name) {
                forcedDot = s
                alog("debug: dot forced to \(s.rawValue)")
            } else {
                alog("debug: unknown -debugDotState '\(name)'")
            }
        }
        if settings.voiceDryRun { alog("voice dry run: no microphone; fake transcript '\(DryRunVoice.transcript)'") }
        if !voiceKitLinked && !settings.voiceDryRun { alog("voice: VoiceKit not linked in this build") }
        refreshDot()

        if settings.launchAtLogin {
            if LoginItem.bundleIsInstalled {
                if let err = LoginItem.set(true) { alog("launch at login: \(err)") }
                alog("launch at login: \(LoginItem.statusText)")
            } else {
                alog("launch at login: skipped (running from \(Bundle.main.bundlePath), not ~/Applications)")
            }
        }

        if let path = UserDefaults.standard.string(forKey: "debugRenderDots") {
            DebugRender.renderDots(to: Paths.expand(path))
        }
        if let show = settings.debugShow {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.debugShow(show) }
        } else if !settings.onboardingDone {
            onboarding.show()
        }
    }

    func shutdown() {
        voice?.cancel()
        client.shutdownIfConnected()
    }

    // MARK: hotkeys

    static func loadHotkeyConfig(_ settings: AppSettings) -> HotkeyConfig {
        var file: [String: String] = [:]
        if let text = try? String(contentsOfFile: AppPaths.configYAML, encoding: .utf8) {
            file = HotkeyConfig.parseBlock(text)
        }
        let (cfg, warnings) = HotkeyConfig.resolve(file: file, overrides: settings.hotkeyOverrides)
        for w in warnings { alog("config: \(w)") }
        return cfg
    }

    private func reloadHotkeys() {
        hotkeys.update(config: AppController.loadHotkeyConfig(settings))
        alog("hotkeys reloaded: voice=\(hotkeys.config.voice) stop=\(hotkeys.config.stop)")
    }

    private func hotkey(_ a: HotkeyAction) {
        switch a {
        case .voice:
            let state = sm.state(now: uptime())
            let action = VoiceKeyPolicy.action(for: state)
            alog("hotkey voice (state \(state.rawValue)) → \(action)")
            switch action {
            case .startListening: startListening()
            case .finishListening: voice?.finish()
            case .stopSpeech: client.call("stop_speech", autoConnect: false)
            case .ignore: break
            }
        case .text:
            alog("hotkey text (double-tap ⌘)")
            if sm.micOpen { voice?.cancel() }
            bar.showInput()
        case .stop:
            alog("hotkey stop")
            stopEverything(source: "stop key")
        case .escape:
            if sm.micOpen {
                alog("esc: listening discarded")
                voice?.cancel()
            } else if bar.mode == .answer {
                bar.hide()
            }
        }
    }

    /// Stop key / Stop button: `stop` to the core (it also stops speech and denies
    /// open questions), cancel listening, hide the transient UI.
    private func stopEverything(source: String) {
        alog("stop (\(source))")
        voice?.cancel()
        if bar.mode == .input { bar.cancelInput() }
        bar.hide()
        if client.connected {
            client.call("stop", autoConnect: false) { r in
                if case .success(let res) = r { alog("stop → stopped=\(res["stopped"] as? Bool ?? false)") }
            }
        }
        refreshDot()
    }

    // MARK: voice

    private func startListening() {
        guard !sm.speaking else { return }   // the mic is never open while Timmy speaks
        if bar.mode == .input { bar.cancelInput() }   // voice replaces an open text field
        let capture: VoiceCapturing
        if settings.voiceDryRun {
            capture = DryRunVoice()
        } else {
            guard let real = makeRealVoiceCapture() else {
                bar.showAnswer("Voice input isn't in this build yet. Double-tap ⌘ to type instead.", isError: true)
                return
            }
            switch MicAccess.status {
            case .authorized:
                capture = real
            case .notDetermined:
                alog("microphone: asking for permission")
                MicAccess.request { [weak self] ok in
                    alog("microphone permission: \(ok ? "granted" : "denied")")
                    if ok { self?.startListening() }
                }
                return
            default:
                bar.showAnswer("Timmy can't use the microphone. Allow it in System Settings › Privacy & Security › Microphone.",
                               isError: true)
                return
            }
        }
        capture.onPartial = { [weak self] text in
            guard let self, self.sm.micOpen else { return }
            self.bar.showListening(text)
        }
        capture.onLevel = { [weak self] v in self?.bar.setLevel(v) }
        capture.onEnd = { [weak self] end in self?.voiceEnded(end) }
        do {
            try capture.start()
        } catch {
            alog("voice: could not start: \(error.localizedDescription)")
            bar.showAnswer("Couldn't start listening: \(error.localizedDescription)", isError: true)
            return
        }
        voice = capture
        sm.micOpened()
        alog("listening started\(settings.voiceDryRun ? " (dry run)" : "")")
        bar.showListening("")
        refreshDot()
    }

    private func voiceEnded(_ end: VoiceEnd) {
        voice = nil
        sm.micClosed()
        refreshDot()
        let text = end.text.trimmingCharacters(in: .whitespacesAndNewlines)
        alog("listening ended reason=\(end.reason) audio=\(String(format: "%.1f", end.audioSeconds))s chars=\(text.count)")
        switch end.reason {
        case .cancelled:
            bar.hide()
        case .error(let m):
            bar.showAnswer("Listening failed: \(m)", isError: true)
        default:
            if text.isEmpty {
                bar.showAnswer("I didn't catch that.", seconds: 3)
            } else {
                send(text, modality: "voice")
            }
        }
    }

    // MARK: requests

    private var muted: Bool { settings.mute || settings.alwaysSilent || settings.voiceDryRun }

    private func send(_ text: String, modality: String, withMuted: Bool = true) {
        var params: JSONDict = ["text": text, "modality": modality]
        if modality == "voice" && withMuted { params["muted"] = muted }
        activity = ["you (\(modality)): \(EventText.clip(text, 160))"]
        streamed = ""
        bar.showStatus(modality == "voice" ? "“\(EventText.clip(text, 120))”" : "Thinking…",
                       caption: "TIMMY · WORKING")
        var id = 0
        id = client.call("handle", params, timeout: nil) { [weak self] result in
            self?.handleReply(id: id, result: result, text: text, modality: modality, sentMuted: withMuted)
        }
        currentHandle = id
        sm.handleSent(id: id)
        alog("handle id=\(id) modality=\(modality) chars=\(text.count)\(modality == "voice" ? " muted=\(muted)" : "")")
        refreshDot()
        updateActivity()
    }

    private func handleReply(id: Int, result: Result<JSONDict, CoreError>, text: String, modality: String, sentMuted: Bool) {
        let now = uptime()
        switch result {
        case .success(let r):
            sm.reply(id: id, ok: true, errorCode: nil, now: now)
            let answer = (r["text"] as? String) ?? (r["summary"] as? String) ?? ""
            alog("handle id=\(id) ok route=\(r["route"] as? String ?? "?") spoken=\(r["spoken"] as? Bool ?? false) chars=\(answer.count)")
            activity.append("answer: " + EventText.clip(answer, 400))
            if currentHandle == id { bar.showAnswer(answer.isEmpty ? "Done." : answer) }
        case .failure(let e):
            // A core from before contract §3 rejects `muted`: retry once without it.
            if e.code == "bad_request" && sentMuted && e.message.contains("muted") {
                alog("core does not know 'muted'; retrying without it")
                sm.reply(id: id, ok: false, errorCode: "stopped", now: now)
                send(text, modality: modality, withMuted: false)
                return
            }
            sm.reply(id: id, ok: false, errorCode: e.code, now: now)
            alog("handle id=\(id) error \(e.code)")
            activity.append("error: \(e.code) \(EventText.clip(e.message, 200))")
            if currentHandle == id {
                switch e.code {
                case "stopped": bar.hide()
                case "busy": bar.showAnswer("Timmy is busy with another request. Press \(hotkeys.config.stop.symbol) to stop it.", isError: true)
                case "unavailable": bar.showAnswer("Couldn't reach Timmy's core: \(e.message)", isError: true)
                default: bar.showAnswer("Something went wrong (\(e.code)): \(EventText.clip(e.message, 200))", isError: true)
                }
            }
            if e.code == "unavailable" { sm.spawnFailed(now: now) }
        }
        if currentHandle == id { currentHandle = nil }
        refreshDot()
        updateActivity()
        touch()
    }

    // MARK: core events

    private func coreEvent(_ name: String, _ data: JSONDict, _ req: Int?, _ origin: Int?) {
        sm.myConn = client.conn
        sm.event(name, data: data, req: req, origin: origin, now: uptime())
        let mine = origin != nil && origin == client.conn && req != nil && req == currentHandle
        if let line = EventText.logLine(event: name, data: data) {
            activity.append(mine || origin == nil ? line : "[other client] " + line)
            if activity.count > 300 { activity.removeFirst(activity.count - 300) }
        }
        if name != "chat_token" { alog("event \(name)\(mine ? "" : " (origin \(origin.map(String.init) ?? "-"))")") }

        switch name {
        case "confirm" where data["confirm_id"] != nil:
            showConfirm(data)
        case "confirm_closed":
            if let id = data["confirm_id"] as? String { confirmCards.removeValue(forKey: id)?.close() }
        case "takeover_request":
            showTakeover(data)
        case "takeover_closed":
            let id = data["takeover_id"] as? String ?? ""
            takeoverCards.removeValue(forKey: id)?.close()
        case "speech_start":
            if sm.micOpen {
                alog("speech started while listening; closing the mic")
                voice?.cancel()
            }
        case "chat_token" where mine:
            streamed += data["text"] as? String ?? ""
            bar.showStatus(EventText.clip(streamed, 600), caption: "TIMMY")
        case "shutdown":
            closeAllCards()
        default:
            if mine, let s = EventText.status(event: name, data: data) { bar.showStatus(s, caption: "TIMMY · WORKING") }
        }
        refreshDot()
        updateActivity()
        touch()
    }

    private func connectionChanged(_ up: Bool) {
        if !up {
            sm.disconnected(now: uptime())
            closeAllCards()
            refreshDot()
        } else {
            sm.myConn = client.conn
        }
        touch()
    }

    private func showConfirm(_ data: JSONDict) {
        guard let id = data["confirm_id"] as? String, confirmCards[id] == nil else { return }
        let card = ConfirmCard(data: data)
        card.onAnswer = { [weak self, weak card] allow, remember in
            alog("confirm \(id) answered allow=\(allow)\(remember ? " remember=true" : "")")
            var p: JSONDict = ["confirm_id": id, "allow": allow]
            if remember { p["remember"] = true }
            self?.client.call("confirm_reply", p) { r in
                switch r {
                case .success(let res):
                    if remember { alog("confirm_reply \(id): remembered=\(res["remembered"] as? Bool ?? false)") }
                case .failure(let e):
                    alog("confirm_reply \(id): \(e.code)")
                    card?.close()
                }
            }
        }
        confirmCards[id] = card
        card.present(belowY: bar.bottomY, offset: CGFloat(confirmCards.count - 1) * 12)
    }

    private func showTakeover(_ data: JSONDict) {
        let id = data["takeover_id"] as? String ?? ""
        guard takeoverCards[id] == nil else { return }
        let card = TakeoverCard(data: data)
        card.onDone = { [weak self] cancel in
            alog("takeover \(id) done cancel=\(cancel)")
            var p: JSONDict = ["cancel": cancel]
            if !id.isEmpty { p["takeover_id"] = id }
            self?.client.call("takeover_done", p)
        }
        takeoverCards[id] = card
        card.present(belowY: bar.bottomY)
    }

    private func closeAllCards() {
        for c in confirmCards.values { c.close() }
        for c in takeoverCards.values { c.close() }
        confirmCards.removeAll()
        takeoverCards.removeAll()
    }

    // MARK: dot

    private func refreshDot() {
        let now = uptime()
        let s = forcedDot ?? sm.state(now: now)
        status.set(s)
        deadlineTimer?.invalidate()
        deadlineTimer = nil
        if forcedDot == nil, let d = sm.nextDeadline(now: now) {
            deadlineTimer = Timer.scheduledTimer(withTimeInterval: max(0.05, d - now + 0.05), repeats: false) { [weak self] _ in
                self?.refreshDot()
                self?.touch()
            }
        }
    }

    private func updateActivity() {
        let now = uptime()
        activityPanel.set(state: forcedDot ?? sm.state(now: now), running: sm.running || sm.foreignRunning(now: now),
                          lines: activity)
    }

    private func toggleActivity() {
        updateActivity()
        if let b = status.item.button { activityPanel.toggle(relativeTo: b) }
    }

    // MARK: idle disconnect (contract §2)

    /// Called after any activity: 30 s after the last one, with nothing running,
    /// speaking or waiting on the user, close the connection.
    private func touch() {
        idleDisconnect?.cancel()
        guard client.connected else { return }
        let w = DispatchWorkItem { [weak self] in self?.checkIdle() }
        idleDisconnect = w
        DispatchQueue.main.asyncAfter(deadline: .now() + AppController.idleDisconnectSeconds, execute: w)
    }

    private func checkIdle() {
        guard client.connected else { return }
        if sm.coreIdle(now: uptime()) && !sm.micOpen && confirmCards.isEmpty && takeoverCards.isEmpty && currentHandle == nil {
            client.disconnect(reason: "idle \(Int(AppController.idleDisconnectSeconds)) s")
        } else {
            touch()
        }
    }

    // MARK: menu

    private func buildMenu() -> NSMenu {
        let m = NSMenu()
        let stop = NSMenuItem(title: "Stop", action: #selector(menuStop), keyEquivalent: "")
        stop.target = self
        m.addItem(stop)
        let mute = NSMenuItem(title: "Mute", action: #selector(menuMute), keyEquivalent: "")
        mute.target = self
        mute.state = settings.mute ? .on : .off
        m.addItem(mute)
        m.addItem(.separator())
        let prefs = NSMenuItem(title: "Settings…", action: #selector(menuSettings), keyEquivalent: ",")
        prefs.target = self
        m.addItem(prefs)
        let logs = NSMenuItem(title: "Open Logs", action: #selector(menuLogs), keyEquivalent: "")
        logs.target = self
        m.addItem(logs)
        if settings.debugMenu || NSEvent.modifierFlags.contains(.option) {
            m.addItem(.separator())
            let debug = NSMenuItem(title: "Debug", action: nil, keyEquivalent: "")
            let sub = NSMenu()
            for s in DotState.allCases {
                let i = NSMenuItem(title: "Dot: \(s.label)", action: #selector(menuForceDot(_:)), keyEquivalent: "")
                i.target = self
                i.representedObject = s.rawValue
                i.state = forcedDot == s ? .on : .off
                sub.addItem(i)
            }
            let live = NSMenuItem(title: "Dot: live", action: #selector(menuForceDot(_:)), keyEquivalent: "")
            live.target = self
            live.state = forcedDot == nil ? .on : .off
            sub.addItem(live)
            debug.submenu = sub
            m.addItem(debug)
        }
        m.addItem(.separator())
        let quit = NSMenuItem(title: "Quit Timmy", action: #selector(menuQuit), keyEquivalent: "q")
        quit.target = self
        m.addItem(quit)
        return m
    }

    @objc private func menuStop() { stopEverything(source: "menu") }

    @objc private func menuMute() {
        settings.mute.toggle()
        muteChanged()
    }

    private func muteChanged() {
        alog("mute \(settings.mute ? "on" : "off")")
        if settings.mute && sm.speaking { client.call("stop_speech", autoConnect: false) }
    }

    @objc private func menuSettings() { settingsWindow.show() }

    @objc private func menuLogs() {
        NSWorkspace.shared.open(URL(fileURLWithPath: Paths.logs, isDirectory: true))
    }

    @objc private func menuForceDot(_ sender: NSMenuItem) {
        forcedDot = (sender.representedObject as? String).flatMap(DotState.named)
        alog("debug: dot \(forcedDot.map { "forced to \($0.rawValue)" } ?? "live")")
        refreshDot()
    }

    @objc private func menuQuit() { NSApp.terminate(nil) }

    // MARK: debug (screenshots)

    /// `-debugShow <what>`: show one piece of UI with sample content, so it can be
    /// checked and screenshotted without a core. Nothing is sent anywhere.
    private func debugShow(_ what: String) {
        alog("debug: show \(what)")
        switch what {
        case "onboarding":
            onboarding.show()
            if let p = UserDefaults.standard.string(forKey: "debugSnapshot") { onboarding.snapshot(to: Paths.expand(p)) }
        case "settings":
            settingsWindow.show()
            if let p = UserDefaults.standard.string(forKey: "debugSnapshot") { settingsWindow.snapshot(to: Paths.expand(p)) }
        case "bar-input": bar.showInput()
        case "bar-listening": bar.showListening("what's my battery")
        case "bar-status": bar.showStatus("Using battery status…", caption: "TIMMY · WORKING")
        case "bar-answer": bar.showAnswer("Your battery is at 84% and charging. About 40 minutes to full.", seconds: 600)
        case "activity":
            activity = ["you (text): what's 2+2", "route: chat", "answer: 2 + 2 is 4."]
            toggleActivity()
        case "confirm-list":
            let paths = (1...14).map { "• ~/Downloads/old-installer-\($0).dmg" }.joined(separator: "\n")
            let card = ConfirmCard(data: [
                "confirm_id": "debug", "plain": "Move 14 items to the Trash:\n" + paths, "tier": 2, "require_click": false,
                "tool": "fs_trash", "args": ["paths": "[14 paths]"], "reason": "deletes files (recoverable from the Trash)",
                "rememberable": true, "rule": "fs.trash", "timeout_s": 600,
            ])
            card.onAnswer = { allow, remember in alog("debug confirm answered allow=\(allow) remember=\(remember) (not sent)") }
            confirmCards["debug"] = card
            card.present(belowY: nil)
        case "confirm", "confirm3":
            let tier3 = what == "confirm3"
            let card = ConfirmCard(data: [
                "confirm_id": "debug", "plain": tier3 ? "Submit the order form on shop.example.test" : "Move “old-notes.txt” to the Trash",
                "tier": tier3 ? 3 : 2, "require_click": tier3, "always_ask": false,
                "source": tier3 ? "the web page shop.example.test" : "",
                "tool": tier3 ? "browser_click" : "fs_trash",
                "args": tier3 ? ["ref": "12", "label": "Place order"] : ["path": "~/Desktop/old-notes.txt"],
                "reason": tier3 ? "submits a form that spends money" : "deletes a file (recoverable from the Trash)",
                "timeout_s": 600, "rememberable": !tier3, "rule": tier3 ? "browser.submit" : "fs.trash",
            ])
            card.onAnswer = { allow, remember in alog("debug confirm answered allow=\(allow) remember=\(remember) (not sent)") }
            confirmCards["debug"] = card
            card.present(belowY: nil)
        case "takeover":
            let card = TakeoverCard(data: ["takeover_id": "debug", "reason": "Log in to example.test", "url": "https://example.test/login"])
            card.onDone = { cancel in alog("debug takeover done cancel=\(cancel) (not sent)") }
            takeoverCards["debug"] = card
            card.present(belowY: nil)
        default:
            alog("debug: unknown -debugShow '\(what)'")
        }
    }
}
