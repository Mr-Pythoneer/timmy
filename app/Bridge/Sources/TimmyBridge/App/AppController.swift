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
    private lazy var panel = TimmyPanel(client: client)
    private let hotkeys: HotkeyMonitor
    private var voice: VoiceCapturing?
    private var forcedDot: DotState?
    private var barInputKey = false
    private var panelKey = false
    private var currentHandle: Int?
    private var streamed = ""
    private var confirmCards: [String: ConfirmCard] = [:] { didSet { coverBar() } }
    private var takeoverCards: [String: TakeoverCard] = [:] { didSet { coverBar() } }
    /// The voice request being worked on, kept in view so the user sees what was heard.
    private var heard = ""
    /// The request whose answer the bar shows (its speech follows the reply).
    private var shownReq: Int?
    private var lastCrash = -Double.infinity
    /// You closed Timmy while something was still finishing: shut down when that's over.
    private var closeWhenDone = false
    private var stage: Stage?
    private var deadlineTimer: Timer?
    private var idleDisconnect: DispatchWorkItem?
    private lazy var onboarding = OnboardingWindow(settings: settings, hotkeys: { [weak self] in self?.hotkeys.config ?? .defaults })
    private lazy var phone = PhoneServer(settings: settings)
    private lazy var settingsWindow: SettingsWindow = {
        let w = SettingsWindow(settings: settings)
        w.hotkeys = { [weak self] in self?.hotkeys.config ?? .defaults }
        w.onHotkeysChanged = { [weak self] in self?.reloadHotkeys() }
        w.onShowOnboarding = { [weak self] in self?.onboarding.show() }
        w.onMuteChanged = { [weak self] in self?.muteChanged() }
        w.phone.onSwitch = { [weak self] in self?.phone.sync() }
        return w
    }()

    private var coreWatch: DispatchSourceFileSystemObject?
    static let idleDisconnectSeconds: TimeInterval = 30

    override init() {
        client = CoreClient(settings: settings)
        hotkeys = HotkeyMonitor(config: AppController.loadHotkeyConfig(AppSettings()))
        super.init()
    }

    // MARK: lifecycle

    func start() {
        watchForCore()
        phone.sync()
        status.onLeftClick = { [weak self] in self?.panel.toggle() }
        status.menuProvider = { [weak self] in self?.buildMenu() ?? NSMenu() }

        client.onEvent = { [weak self] name, data, req, origin in self?.coreEvent(name, data, req, origin) }
        client.onConnectionChange = { [weak self] up in self?.connectionChanged(up) }
        client.onCrash = { [weak self] in self?.coreCrashed() }
        client.onSpawning = { [weak self] in
            alog("core not running; starting it")
            // Only while a request waits for it: a restart after a crash must not cover the message about the crash.
            if self?.currentHandle != nil { self?.bar.showStatus("Starting Timmy…") }
        }

        bar.onSubmit = { [weak self] text in self?.send(text, modality: "text") }
        bar.onCancelInput = { alog("text input cancelled") }
        bar.onEscape = { [weak self] in self?.closeTimmy(source: "esc") }
        bar.onUserClose = { [weak self] in self?.userClosed("bar") }
        bar.onInputKeyChange = { [weak self] key in
            guard let self else { return }
            if self.barInputKey != key { alog("text input \(key ? "is key" : "no longer key")") }
            self.barInputKey = key
            self.updateTextFieldKey()
        }
        bar.onExpand = { [weak self] answered in self?.panel.show(tab: answered ? .chat : .thinking) }
        bar.voiceKey = { [weak self] in self?.hotkeys.config.voice.symbol ?? "The voice key" }
        bar.holdFactor = { [weak self] in self?.settings.answerHold ?? 1 }

        panel.onStop = { [weak self] in self?.stopEverything(source: "panel") }
        panel.onSend = { [weak self] text in self?.send(text, modality: "text") }
        panel.onConfirmAnswer = { [weak self] id, allow in self?.answerConfirm(id, allow: allow, remember: false, from: "panel") }
        panel.onKeyChange = { [weak self] key in
            guard let self else { return }
            self.panelKey = key
            self.updateTextFieldKey()
        }
        panel.onVisibilityChange = { [weak self] open in
            self?.touch()
            self?.syncTakeoverCard()
            if open { self?.closeWhenDone = false } else { self?.userClosed("panel") }
        }
        panel.debugCardCount = { [weak self] in self?.takeoverCards.count ?? 0 }

        hotkeys.onAction = { [weak self] a in self?.hotkey(a) }
        if !DebugFlags.isolated { hotkeys.start() }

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

        if settings.launchAtLogin && !DebugFlags.isolated {
            if LoginItem.bundleIsInstalled {
                if let err = LoginItem.set(true) { alog("launch at login: \(err)") }
                alog("launch at login: \(LoginItem.statusText)")
            } else {
                alog("launch at login: skipped (running from \(Bundle.main.bundlePath), not ~/Applications)")
            }
        }

        if let path = LaunchArgs.string("debugRenderDots") {
            DebugRender.renderDots(to: Paths.expand(path))
        }
        if let show = settings.debugShow {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.debugShow(show) }
        } else if !settings.onboardingDone {
            onboarding.show()
        }
        if DebugFlags.staged, let path = LaunchArgs.string("debugRecord") {
            let st = Stage()
            stage = st
            Task { @MainActor in await st.record(to: Paths.expand(path), seconds: max(3, LaunchArgs.double("debugRecordSeconds"))) }
        }
        if LaunchArgs.bool("debugStageInput") {      // type a request into the bar, as double-tap ⌘ would
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { self.bar.showInput(); self.bar.debugType("what is on today") }
        }
        if LaunchArgs.bool("debugStageVoice") {      // the dry-run voice: partial words, then send
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { self.startListening() }
        }
        if let ask = LaunchArgs.string("debugAsk"), !ask.isEmpty {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                alog("debug: sending a text request (-debugAsk)")
                self.send(ask, modality: LaunchArgs.string("debugAskModality") == "voice" ? "voice" : "text")
                if LaunchArgs.string("debugSelfTest") == "bar" { self.barSelfTest() }
                if LaunchArgs.string("debugSelfTest") == "crash" { self.crashSelfTest() }
                if LaunchArgs.string("debugSelfTest") == "close" { self.closeSelfTest() }
            }
        }
        if let dir = LaunchArgs.string("debugPanelShots") {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                self.debugPanelShots(into: Paths.expand(dir)) {
                    switch LaunchArgs.string("debugSelfTest") {
                    case "panel": self.panel.runSelfTest {}
                    case "confirm": self.panel.runConfirmSelfTest {}
                    default: break
                    }
                }
            }
        }
    }

    func shutdown() {
        voice?.cancel()
        phone.stop()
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
            closeWhenDone = false
            if sm.micOpen { voice?.cancel() }
            bar.showInput()
            headStart()
        case .stop:
            alog("hotkey stop")
            stopEverything(source: "stop key")
        case .escape:
            if closePolicy.escapeCloses { closeTimmy(source: "esc") }
        }
    }

    // MARK: closing

    private var closePolicy: ClosePolicy {
        var p = ClosePolicy()
        p.barShown = bar.mode != .hidden
        p.listening = sm.micOpen
        p.speaking = sm.speaking
        p.cardShown = !confirmCards.isEmpty || !takeoverCards.isEmpty
        p.panelOpen = panel.isOpen
        p.running = currentHandle != nil || sm.working
        p.needsYou = sm.needsYou
        p.foreign = sm.foreignRunning(now: uptime())
        p.takeover = panel.pendingTakeover != nil || !takeoverCards.isEmpty
        return p
    }

    /// Esc or the stop key: end the task, the speech and the listening, and shut the core down with its models.
    /// With the panel open only the work stops; closing the panel shuts down the rest.
    private func closeTimmy(source: String) {
        alog("close (\(source))")
        if sm.micOpen { voice?.cancel() }
        bar.hide()
        if panel.isOpen {
            client.call("stop", autoConnect: false)
            closeWhenDone = false
        } else {
            closeWhenDone = false
            client.closeCore()
            closeAllCards()
        }
        refreshDot()
    }

    /// You closed the answer or the panel. Work still going on finishes first.
    private func userClosed(_ what: String) {
        closeWhenDone = true
        closeIfDone(what)
    }

    private func closeIfDone(_ what: String) {
        guard closeWhenDone, closePolicy.nothingLeft else { return }
        closeWhenDone = false
        alog("close (\(what) closed, nothing running)")
        client.closeCore()
        refreshDot()
    }

    /// Stop key / Stop button: `stop` to the core (it also stops speech and denies
    /// open questions), cancel listening, hide the transient UI.
    private func stopEverything(source: String) {
        guard panel.isOpen else { return closeTimmy(source: source) }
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
        closeWhenDone = false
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
        headStart()
        alog("listening started\(settings.voiceDryRun ? " (dry run)" : "")")
        bar.showListening("")
        refreshDot()
    }

    /// The core and its model start while the user is still talking or typing, not after (D-65).
    private func headStart() {
        client.call("warm") { r in
            if case .failure(let e) = r { alog("head start: \(e.message)") }
        }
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

    private func updateTextFieldKey() {
        hotkeys.textFieldIsKey = barInputKey || panelKey
    }

    private func send(_ text: String, modality: String, withMuted: Bool = true, retry: Bool = false) {
        var params: JSONDict = ["text": text, "modality": modality]
        if modality == "voice" && withMuted { params["muted"] = muted }
        streamed = ""
        closeWhenDone = false
        heard = modality == "voice" ? "“\(EventText.clip(text, 120))”" : ""
        bar.showStatus("Thinking…", heard: heard)
        var id = 0
        id = client.call("handle", params, timeout: nil) { [weak self] result in
            self?.handleReply(id: id, result: result, text: text, modality: modality, sentMuted: withMuted)
        }
        currentHandle = id
        shownReq = id
        sm.handleSent(id: id)
        if !retry { panel.requestStarted(text, modality: modality, req: id) } else { panel.requestRetried(req: id) }
        alog("handle id=\(id) modality=\(modality) chars=\(text.count)\(modality == "voice" ? " muted=\(muted)" : "")")
        refreshDot()
    }

    private func handleReply(id: Int, result: Result<JSONDict, CoreError>, text: String, modality: String, sentMuted: Bool) {
        let now = uptime()
        switch result {
        case .success(let r):
            sm.reply(id: id, ok: true, errorCode: nil, now: now)
            let answer = (r["text"] as? String) ?? (r["summary"] as? String) ?? ""
            alog("handle id=\(id) ok route=\(ReplyRoute.name(r["route"])) spoken=\(r["spoken"] as? Bool ?? false) chars=\(answer.count)")
            if currentHandle == id {
                bar.showAnswer(answer.isEmpty ? "Done." : answer, announce: !(r["spoken"] as? Bool ?? false))
                if LaunchArgs.bool("debugBarStats") { alog("bar stats: \(bar.stats.line)") }
                panel.requestFinished(answer: answer, error: nil)
            }
        case .failure(let e):
            // A core from before contract §3 rejects `muted`: retry once without it.
            if e.code == "bad_request" && sentMuted && e.message.contains("muted") {
                alog("core does not know 'muted'; retrying without it")
                sm.reply(id: id, ok: false, errorCode: "stopped", now: now)
                send(text, modality: modality, withMuted: false, retry: true)
                return
            }
            sm.reply(id: id, ok: false, errorCode: e.code, now: now)
            alog("handle id=\(id) error \(e.code)")
            if currentHandle == id {
                panel.requestFinished(answer: nil, error: e.code == "stopped" ? "Stopped." : Self.errorText(e, stopKey: hotkeys.config.stop.symbol))
                switch e.code {
                case "stopped": bar.hide()
                case "busy": bar.showAnswer("Timmy is busy with another request. Press \(hotkeys.config.stop.symbol) to stop it.", isError: true)
                case "lost": bar.showAnswer(Self.errorText(e, stopKey: ""), isError: true)
                case "unavailable": bar.showAnswer("Couldn't reach Timmy's core: \(e.message)", isError: true)
                default: bar.showAnswer("Something went wrong (\(e.code)): \(EventText.clip(e.message, 200))", isError: true)
                }
            }
            if ["unavailable", "lost"].contains(e.code) { sm.spawnFailed(now: now) }
        }
        if currentHandle == id { currentHandle = nil }
        refreshDot()
        touch()
        closeIfDone("bar")
    }

    static func errorText(_ e: CoreError, stopKey: String) -> String {
        switch e.code {
        case "busy": return "Timmy is busy with another request. Press \(stopKey) to stop it."
        case "lost": return "Timmy crashed partway through that. It's starting again. Nothing was repeated, and part of it may already be done. Ask again if you still want it."
        case "unavailable": return "Couldn't reach Timmy's core: \(e.message)"
        default: return "Something went wrong (\(e.code)): \(EventText.clip(e.message, 200))"
        }
    }

    // MARK: core events

    private func coreEvent(_ name: String, _ data: JSONDict, _ req: Int?, _ origin: Int?) {
        if name == "browser_frame" {   // up to 5/s, subscribers only: straight to the panel, no log line
            panel.coreEvent(name, data, req: req, origin: origin)
            return
        }
        sm.myConn = client.conn
        sm.event(name, data: data, req: req, origin: origin, now: uptime())
        let mine = origin != nil && origin == client.conn && req != nil && req == currentHandle
        if !["chat_token", "answer_token", "speech_sentence", "page"].contains(name) { alog("event \(name)\(mine ? "" : " (origin \(origin.map(String.init) ?? "-"))")") }
        panel.coreEvent(name, data, req: req, origin: origin)

        switch name {
        case "confirm" where data["confirm_id"] != nil:
            showConfirm(data)
        case "confirm_closed":
            if let id = data["confirm_id"] as? String { confirmCards.removeValue(forKey: id)?.close() }
        case "takeover_request":
            // The panel opens itself on Browser with its own Hand back; the small card is only for when it
            // isn't showing (one hand-back button, not two).
            if !panel.isOpen { showTakeover(data) }
        case "takeover_closed":
            let id = data["takeover_id"] as? String ?? ""
            takeoverCards.removeValue(forKey: id)?.close()
        case "takeover_end", "browser_closed":
            closeTakeoverCards()
        case "speech_start":
            if sm.micOpen {
                alog("speech started while listening; closing the mic")
                voice?.cancel()
            }
            if spokenHere(req, origin) { bar.speechStarted() }
        case "speech_sentence" where spokenHere(req, origin):
            bar.speechSentence(data["text"] as? String ?? "")
        case "speech_end" where spokenHere(req, origin):
            bar.speechEnded()
        case "chat_token" where mine, "answer_token" where mine:
            streamed += data["text"] as? String ?? ""
            if !streamed.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { bar.showStreaming(streamed) }
        case "answer_reset" where mine:
            streamed = ""
            bar.showStatus("Working on it…", heard: heard)
        case "shutdown":
            closeAllCards()
        default:
            if mine, let s = EventText.status(event: name, data: data) { bar.showStatus(s, heard: heard) }
        }
        refreshDot()
        touch()
        closeIfDone("bar")
    }

    /// Speech belongs to the answer on the bar: our connection, and the last request it answered.
    private func spokenHere(_ req: Int?, _ origin: Int?) -> Bool {
        origin != nil && origin == client.conn && req != nil && req == shownReq
    }

    private func coverBar() { bar.covered = !(confirmCards.isEmpty && takeoverCards.isEmpty) }

    /// The core died. Start a new one now, not at the next request: it also stops the model server the old one left
    /// behind, which holds gigabytes (core/recovery.py). At most once a minute, in case it dies again at once.
    private func coreCrashed() {
        guard uptime() - lastCrash > 60 else { return alog("core crashed again within a minute; not restarting it until the next request") }
        lastCrash = uptime()
        client.call("ping", timeout: 30) { r in
            if case .failure(let e) = r { alog("core did not come back: \(e)") } else { alog("core is back after a crash") }
        }
    }

    private func connectionChanged(_ up: Bool) {
        if !up {
            bar.speechEnded()
            sm.disconnected(now: uptime())
            closeAllCards()
            refreshDot()
        } else {
            sm.myConn = client.conn
        }
        panel.connectionChanged(up)
        touch()
    }

    private func showConfirm(_ data: JSONDict) {
        guard let id = data["confirm_id"] as? String, confirmCards[id] == nil else { return }
        let card = ConfirmCard(data: data)
        card.onAnswer = { [weak self] allow, remember in
            self?.answerConfirm(id, allow: allow, remember: remember, from: "card")
        }
        confirmCards[id] = card
        card.present(avoiding: bar.frame, offset: CGFloat(confirmCards.count - 1) * 12)
    }

    /// Allow/Deny from the card or the panel's Log tab (both are real-click-only for Allow).
    private func answerConfirm(_ id: String, allow: Bool, remember: Bool, from: String) {
        alog("confirm \(id) answered allow=\(allow)\(remember ? " remember=true" : "") (\(from))")
        var p: JSONDict = ["confirm_id": id, "allow": allow]
        if remember { p["remember"] = true }
        client.call("confirm_reply", p) { [weak self] r in
            switch r {
            case .success(let res):
                if remember { alog("confirm_reply \(id): remembered=\(res["remembered"] as? Bool ?? false)") }
            case .failure(let e):
                alog("confirm_reply \(id): \(e.code)")
                self?.confirmCards.removeValue(forKey: id)?.close()
            }
        }
    }

    private func closeTakeoverCards() {
        for c in takeoverCards.values { c.close() }
        takeoverCards.removeAll()
    }

    /// Exactly one way to hand back is on screen: the panel's bar while it's open, the card while it's closed.
    private func syncTakeoverCard() {
        if panel.isOpen {
            closeTakeoverCards()
        } else if let t = panel.pendingTakeover {
            showTakeover(t)
        }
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
        card.present(avoiding: bar.frame)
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
        panel.setState(s, running: sm.running || sm.foreignRunning(now: now))
        deadlineTimer?.invalidate()
        deadlineTimer = nil
        if forcedDot == nil, let d = sm.nextDeadline(now: now) {
            deadlineTimer = Timer.scheduledTimer(withTimeInterval: max(0.05, d - now + 0.05), repeats: false) { [weak self] _ in
                self?.refreshDot()
                self?.touch()
            }
        }
    }

    // MARK: a core somebody else started (D-63)

    /// Your phone and the robot start the core themselves. The app joins it, so its questions show up here too, and the
    /// models are freed when it's done.
    private func watchForCore() {
        let fd = open((AppPaths.coreSocket as NSString).deletingLastPathComponent, O_EVTONLY)
        guard fd >= 0 else { return alog("can't watch for a core") }
        let w = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: .write, queue: .main)
        w.setEventHandler { [weak self] in
            // The socket appears a moment before the core answers on it.
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                guard let self, !self.client.connected, FileManager.default.fileExists(atPath: AppPaths.coreSocket) else { return }
                self.client.call("ping", spawn: false) { _ in }
            }
        }
        w.setCancelHandler { Darwin.close(fd) }
        w.resume()
        coreWatch = w
    }

    // MARK: idle disconnect (contract §2)

    /// Called after any activity: 30 s after the last one, with nothing on screen, running, speaking or waiting
    /// on the user, shut the core down. With the panel open only the connection closes.
    private func touch() {
        idleDisconnect?.cancel()
        guard client.connected else { return }
        let w = DispatchWorkItem { [weak self] in self?.checkIdle() }
        idleDisconnect = w
        DispatchQueue.main.asyncAfter(deadline: .now() + AppController.idleDisconnectSeconds, execute: w)
    }

    private func checkIdle() {
        guard client.connected else { return }
        if closePolicy.nothingLeft {
            // Your phone or the robot may have asked for something that has been quiet for a while. That isn't ours to end.
            client.call("status", timeout: 5, autoConnect: false) { [weak self] r in
                guard let self else { return }
                if case .success(let s) = r, s["busy"] as? Bool == true { return self.touch() }
                guard self.closePolicy.nothingLeft else { return self.touch() }
                alog("close (nothing on screen for \(Int(AppController.idleDisconnectSeconds)) s)")
                self.client.closeCore()
            }
        } else if bar.mode == .hidden && sm.coreIdle(now: uptime()) && !sm.micOpen && confirmCards.isEmpty && takeoverCards.isEmpty && currentHandle == nil
            && !panel.wantsConnection {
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

    /// `-debugPanelShots <dir>`: once a run has been seen (a fake core replays one), draw each
    /// tab of the panel into <dir>/panel-<tab>.png. Use with `-debugOffscreen YES`.
    private func debugPanelShots(into dir: String, waited: Double = 0, then: @escaping () -> Void = {}) {
        // Ready when a run has finished, or has been waiting quietly (a takeover or a question) for 3 s.
        let quiet = uptime() - (panel.timeline.lastActivity ?? .greatestFiniteMagnitude) > 3
        let ready = !panel.timeline.isEmpty && (!panel.timeline.running || quiet)
        if !ready && waited < 40 {
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) { self.debugPanelShots(into: dir, waited: waited + 1, then: then) }
            return
        }
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        let tabs = TimmyPanel.Tab.allCases
        func shoot(_ i: Int) {
            guard i < tabs.count else {
                alog("debug: panel shots done")
                then()
                return
            }
            panel.show(tab: tabs[i])
            DispatchQueue.main.asyncAfter(deadline: .now() + 2.5) {
                let prefix = LaunchArgs.string("debugPanelShotsPrefix") ?? "panel-"
                self.panel.snapshot(to: dir + "/\(prefix)\(tabs[i].title.lowercased()).png")
                shoot(i + 1)
            }
        }
        shoot(0)
    }

    /// `-debugShow <what>`: show one piece of UI with sample content, so it can be
    /// checked and screenshotted without a core. Nothing is sent anywhere.
    private func debugShow(_ what: String) {
        alog("debug: show \(what)")
        switch what {
        case "onboarding":
            onboarding.show()
            if let p = LaunchArgs.string("debugSnapshot") { onboarding.snapshot(to: Paths.expand(p)) }
        case "settings":
            settingsWindow.show()
            if let p = LaunchArgs.string("debugSnapshot") { settingsWindow.snapshot(to: Paths.expand(p)) }
        case "settings-phone":          // drawn, never shown, with a made-up code
            settingsWindow.select(tab: 2)
            settingsWindow.phone.show(code: "ABCD-2345", address: "https://my-mac.example.ts.net")
            if let p = LaunchArgs.string("debugSnapshot") {
                settingsWindow.drawHidden(to: Paths.expand(p)) { alog("shots done") }
            }
        case "settings-apps":           // drawn, never shown
            settingsWindow.select(tab: 1)
            guard let p = LaunchArgs.string("debugSnapshot") else { return }
            settingsWindow.drawHidden(to: Paths.expand(p)) { [settingsWindow] in settingsWindow.defaultApps.selfTest(); alog("shots done") }
        case "bar-input": bar.showInput()
        case "bar-listening": bar.showListening("what's my battery")
        case "bar-status": bar.showStatus("Checking your Mac…", heard: "“what's my battery at”")
        case "bar-answer": bar.showAnswer("Your battery is at 84% and charging. About 40 minutes to full.", seconds: 600)
        case "activity", "panel":
            panel.show(tab: nil)
        case _ where what.hasPrefix("panel-"):
            panel.show(tab: TimmyPanel.Tab.named(String(what.dropFirst(6))) ?? .thinking)
        case "confirm-list":
            let paths = (1...14).map { "• ~/Downloads/old-installer-\($0).dmg" }.joined(separator: "\n")
            let card = ConfirmCard(data: [
                "confirm_id": "debug", "plain": "Move 14 items to the Trash:\n" + paths, "tier": 2, "require_click": false,
                "tool": "fs_trash", "args": ["paths": "[14 paths]"], "reason": "deletes files (recoverable from the Trash)",
                "rememberable": true, "rule": "fs.trash", "timeout_s": 600,
            ])
            card.onAnswer = { allow, remember in alog("debug confirm answered allow=\(allow) remember=\(remember) (not sent)") }
            confirmCards["debug"] = card
            card.present(avoiding: nil)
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
            card.present(avoiding: nil)
        case "takeover":
            let card = TakeoverCard(data: ["takeover_id": "debug", "reason": "Log in to example.test", "url": "https://example.test/login"])
            card.onDone = { cancel in alog("debug takeover done cancel=\(cancel) (not sent)") }
            takeoverCards["debug"] = card
            card.present(avoiding: nil)
        case "drag-test": dragSelfTest()
        case "bar-shots": barShots()
        case "glass": glassShots()
        default:
            alog("debug: unknown -debugShow '\(what)'")
        }
    }

    /// `-debugShow drag-test` (with -debugOffscreen YES): drag the bar and a card in-process.
    private func dragSelfTest() {
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }
        func drag(_ fx: PopupSurface, by d: NSPoint, movable: Bool = true) {
            fx.press(at: NSPoint(x: 500, y: 500), movable: movable)
            fx.move(to: NSPoint(x: 500 + d.x / 2, y: 500 + d.y / 2))
            fx.move(to: NSPoint(x: 500 + d.x, y: 500 + d.y))
            fx.release()
        }
        guard DebugFlags.offscreen, let screen = activeScreen() else { return alog("selftest: needs -debugOffscreen YES") }
        PopupPlacer.bar.spot = nil
        PopupPlacer.card.spot = nil
        bar.showStatus("Working…")
        let home = bar.frame ?? .zero, fx = bar.debugFx
        check("the bar starts top center", abs(home.midX - screen.frame.midX) < 1)
        for s in NSScreen.screens {
            let f = PopupPlacer.bar.frame(size: NSSize(width: TopBar.maxWidth, height: 300), on: s)
            let notch = s.safeAreaInsets.top, menu = s.frame.maxY - s.visibleFrame.maxY
            check("display \(Int(s.frame.width))x\(Int(s.frame.height)), notch \(Int(notch)), menu bar \(Int(menu)): clear of both, on that display",
                  s.frame.contains(f) && f.maxY <= s.frame.maxY - max(notch, menu) - 8 && abs(f.midX - s.frame.midX) < 1)
        }
        bar.debugSettle()
        let mid = fx.convert(NSPoint(x: 60, y: fx.bounds.midY), to: fx.superview)
        check("the text is part of the draggable background", fx.hitTest(mid) === fx)
        drag(fx, by: NSPoint(x: -300, y: -400))
        let moved = bar.frame ?? .zero
        check("dragging moves the bar", abs(moved.midX - home.midX + 300) <= 1 && abs(moved.maxY - home.maxY + 400) <= 1)
        bar.showStatus("Working on something with a much longer status line that needs more than one row of text to show it all, so it grows.")
        check("a new status keeps the spot", abs((bar.frame?.midX ?? 0) - moved.midX) <= 1 && bar.frame?.maxY == moved.maxY)
        fx.press(at: NSPoint(x: 500, y: 500), movable: true)
        fx.move(to: NSPoint(x: 540, y: 520))
        let held = bar.frame ?? .zero
        bar.showStatus("Short again")
        check("a status change mid-drag doesn't pull it away", abs((bar.frame?.midX ?? 0) - held.midX) <= 1 && bar.frame?.maxY == held.maxY)
        fx.move(to: NSPoint(x: 500, y: 500))
        fx.release()
        bar.hide()
        bar.showAnswer("Done.", seconds: 600)
        check("the spot is remembered after hiding", abs((bar.frame?.midX ?? 0) - moved.midX) <= 1 && bar.frame?.maxY == moved.maxY)
        drag(fx, by: NSPoint(x: 0, y: -40))
        check("dragging an answer doesn't dismiss it", bar.mode == .answer)
        let card = TakeoverCard(data: ["takeover_id": "debug", "reason": "Log in to example.test"])
        card.present(avoiding: bar.frame)
        check("a card keeps clear of the bar", !(bar.frame ?? .zero).intersects(card.panel.frame))
        let before = card.panel.frame
        drag(card.fx, by: NSPoint(x: 200, y: 200), movable: false)
        check("a scripted drag can't move a card", card.panel.frame == before)
        drag(card.fx, by: NSPoint(x: 5000, y: 0))
        check("a card dragged too far comes back on screen", screen.visibleFrame.contains(card.panel.frame) && card.panel.frame != before)
        card.close()
        fx.press(at: .zero, movable: true)
        fx.move(to: NSPoint(x: 2, y: 1))
        fx.release()
        check("a plain click still dismisses an answer", bar.mode == .hidden)
        bar.showStatus("Back home")
        if let f = bar.frame { drag(fx, by: NSPoint(x: home.minX - f.minX + 10, y: home.maxY - f.maxY - 10)) }
        check("dropped near the top center, it snaps back", PopupPlacer.bar.spot == nil && bar.frame?.maxY == home.maxY)
        bar.hide()
        PopupPlacer.bar.spot = nil
        PopupPlacer.card.spot = nil
        alog("selftest: done")
    }

    // MARK: bar self-tests (hidden copy only)

    /// `-debugShow bar-shots -debugSnapshot DIR`: draw every state of the bar and the cards into DIR.
    private func barShots() {
        guard DebugFlags.offscreen, let dir = LaunchArgs.string("debugSnapshot").map(Paths.expand) else { return }
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        let long = "**Today** you have 3 events:\n- *9:30* Standup with the `core` team\n- 1:00 Lunch, see [the menu](https://example.com/menu)\n"
            + "- 7:00 PM Gym\n\nThe rest of the day is free, so that is a good time to finish the write-up you mentioned."
        let steps: [(String, () -> Void)] = [
            ("listening-empty", { self.bar.showListening("") }), ("listening", { self.bar.showListening("what's my battery at") }),
            ("status-voice", { self.bar.showStatus("Checking your Mac…", heard: "“what's my battery at”") }),
            ("status", { self.bar.showStatus("Opening Notes…") }),
            ("streaming", { self.bar.showStreaming(String(long.prefix(120))) }), ("answer", { self.bar.showAnswer(long, seconds: 600) }),
            ("speaking", { self.bar.speechStarted(); self.bar.speechSentence("The rest of the day is free, so that is a good time to finish the write-up you mentioned.") }),
            ("short", { self.bar.hide(); self.bar.showAnswer("Your battery is at 84% and charging.", seconds: 600) }),
            ("error", { self.bar.showAnswer("Couldn't reach Timmy's core: connection refused", isError: true, seconds: 600) }),
            ("input", { self.bar.showInput() }),
            ("confirm", { self.bar.hide(); self.debugShow("confirm") }), ("confirm3", { self.closeAllCards(); self.debugShow("confirm3") }),
            ("confirm-list", { self.closeAllCards(); self.debugShow("confirm-list") }),
            ("takeover", { self.closeAllCards(); self.debugShow("takeover") }),
        ]
        func run(_ i: Int) {
            guard i < steps.count else { alog("selftest: shots done"); return }
            steps[i].1()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) {
                let card: Card? = self.confirmCards.values.first ?? self.takeoverCards.values.first
                (card?.fx ?? self.bar.debugFx).snapshot(to: dir + "/\(steps[i].0).png")
                run(i + 1)
            }
        }
        run(0)
    }

    private func glassShots() {
        guard DebugFlags.offscreen, let dir = LaunchArgs.string("debugSnapshot").map(Paths.expand) else { return }
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        Task { @MainActor in
            let t = GlassTest(dir: dir)
            bar.showStatus("Checking your calendar…", heard: "“what's on today”")
            bar.debugSettle()
            await t.shoot(bar.debugFx, name: "status")
            bar.showAnswer("You have **two** events today:\n- Standup at 9:30 with the `core` team\n- Gym at 7 in the evening, "
                           + "see [the plan](https://example.com/plan)", seconds: 600)
            bar.debugSettle()
            await t.shoot(bar.debugFx, name: "answer")
            debugShow("confirm3")
            if let c = confirmCards["debug"] { c.panel.layoutIfNeeded(); await t.shoot(c.fx, name: "confirm") }
            t.close()
            alog("selftest: shots done")
        }
    }

    /// `-debugAsk … -debugSelfTest bar` against tools/fake_core.py --scenario answer: the whole path from core
    /// events to the bar, sampled every 10 ms.
    /// `-debugAsk … -debugSelfTest crash` against fake_core.py --scenario crash: the core dies mid-request.
    /// Esc in the middle of a task, then a new request at once, then closing with nothing running.
    private func closeSelfTest() {
        guard DebugFlags.isolated else { return }
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }
        func after(_ s: Double, _ f: @escaping () -> Void) { DispatchQueue.main.asyncAfter(deadline: .now() + s, execute: f) }
        /// Calls back with the seconds until the core and its socket are gone (nil: still there after 10 s).
        func whenGone(_ since: Double, _ done: @escaping (Double?) -> Void) {
            Timer.scheduledTimer(withTimeInterval: 0.02, repeats: true) { t in
                let gone = !FileManager.default.fileExists(atPath: AppPaths.coreSocket)
                guard gone || uptime() - since > 10 else { return }
                t.invalidate()
                done(gone ? uptime() - since : nil)
            }
        }
        after(1.5) {
            check("a task is running and shown", self.currentHandle != nil && self.bar.mode != .hidden)
            let t0 = uptime()
            self.hotkey(.escape)
            check("esc hides the bar at once", self.bar.mode == .hidden)
            check("the request is over, no error on screen", self.currentHandle == nil && !self.sm.working && self.bar.mode == .hidden)
            check("not connected any more", !self.client.connected)
            whenGone(t0) { s in
                check("the core is gone (\(String(format: "%.2f", s ?? -1)) s)", s != nil)
                self.hotkey(.escape)
                check("esc again does nothing", !self.client.connected)
                self.client.call("status", timeout: 30) { r in           // starts the real core
                    if case .success = r { check("the next request starts a new core", true) } else { check("the next request starts a new core", false) }
                    let t1 = uptime()
                    self.client.closeCore()
                    self.client.call("status", timeout: 40) { r in       // asked again while the old one is leaving
                        if case .success = r { check("asking again right after closing works (\(String(format: "%.1f", uptime() - t1)) s)", true) }
                        else { check("asking again right after closing works: \(r)", false) }
                        self.bar.showAnswer("Done.")
                        let t2 = uptime()
                        self.bar.debugClick()
                        check("a click on the answer closes it", self.bar.mode == .hidden)
                        whenGone(t2) { s in
                            check("and the real core is gone (\(String(format: "%.2f", s ?? -1)) s)", s != nil)
                            check("no crash was reported", self.lastCrash == -Double.infinity)
                            alog("selftest: done")
                        }
                    }
                }
            }
        }
    }

    private func crashSelfTest() {
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }
        let t0 = uptime()
        var message = "", wentDown = false
        Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { timer in
            if self.bar.mode == .answer, message.isEmpty { message = self.bar.debugText; wentDown = !self.client.connected }
            let back = wentDown && self.client.connected
            guard back || uptime() - t0 > 30 else { return }
            timer.invalidate()
            check("it says it crashed and that nothing was repeated", message.contains("crashed") && message.contains("Nothing was repeated"))
            check("a new core is up without being asked (\(String(format: "%.1f", uptime() - t0)) s after the request)", back)
            check("the request is over, not stuck", self.currentHandle == nil && !self.sm.working)
            self.client.call("status") { r in
                if case .success(let s) = r { check("the new core is idle: nothing was sent again", s["busy"] as? Bool == false) }
                else { check("the new core answers", false) }
                alog("selftest: done")
            }
        }
    }

    private func barSelfTest() {
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") \(what)") }
        guard DebugFlags.offscreen else { return }
        PopupPlacer.bar.spot = nil
        let t0 = uptime()
        var modes: [TopBar.Mode] = [], texts: [String] = [], widths: [CGFloat] = [], heights: [CGFloat] = [], spoken: [String] = []
        var statuses: [String] = [], animated = false, offCenter = false, underMenu = true, shrank = false, reset = false
        var markers = false, heldWhileSpeaking = true, wasSpeaking = false
        bar.debugOnWords = { text in      // every update, not samples: macOS throttles timers while a game runs
            if let last = texts.last, text.count < last.count { reset = true; texts = [] }
            texts.append(text)
            if text.contains("**") { markers = true }
        }
        bar.debugOnStatus = { if statuses.last != $0 { statuses.append($0) } }
        let timer = Timer(timeInterval: 0.01, repeats: true) { timer in
            let m = self.bar.mode
            if modes.last != m { modes.append(m); widths = []; heights = [] }
            if let f = self.bar.debugFx.window?.frame, m != .hidden {
                // The display the bar is on: the mouse may have moved to another one since the test began.
                guard let screen = NSScreen.screens.first(where: { $0.frame.contains(NSPoint(x: f.midX, y: f.midY)) }) else { offCenter = true; return }
                if abs(f.midX - screen.frame.midX) > 1 { offCenter = true }
                if f.maxY > transientTop(on: screen) { underMenu = false }
                if m == .streaming, let w = widths.last, let h = heights.last, f.width < w - 4 || f.height < h - 4 { shrank = true }
                widths.append(f.width); heights.append(f.height)
            }
            if self.bar.isAnimating { animated = true }
            if let s = self.bar.debugSpoken, spoken.last != s { spoken.append(s) }
            if self.sm.speaking { wasSpeaking = true; if self.bar.willDismiss { heldWhileSpeaking = false } }
            guard (wasSpeaking && !self.sm.speaking && m == .answer) || uptime() - t0 > 20 else { return }
            timer.invalidate()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) {
                check("status, words arriving, answer: \(modes)", Array(modes.suffix(3)) == [.status, .streaming, .answer])
                check("plain-word statuses: \(statuses)", statuses.contains("Checking your calendar…"))
                check("the words arrive in many steps (\(texts.count))", texts.count >= 25)
                check("each step extends the last one", zip(texts, texts.dropFirst()).allSatisfy { $1.hasPrefix($0) })
                check("no Markdown marks flash by", !markers)
                check("a taken-back answer is cleared", reset)
                check("the bar only grows while words arrive", !shrank)
                check(Look.reduceMotion ? "Reduce Motion: nothing springs" : "it springs open", animated == !Look.reduceMotion)
                check(Look.reduceTransparency ? "Reduce Transparency: opaque" : "it is glass", self.bar.debugFx.isGlass == !Look.reduceTransparency)
                check("it stays centered below the menu bar", !offCenter && underMenu)
                check("the spoken sentence is marked, in order: \(spoken.count)", spoken.count == 3 && spoken.first?.hasPrefix("You have two events") == true)
                check("it waits while Timmy talks", wasSpeaking && heldWhileSpeaking)
                check("then the dismiss clock runs, and the mark is gone", self.bar.willDismiss && self.bar.debugSpoken == nil)
                let card = TakeoverCard(data: ["takeover_id": "t", "reason": "Log in to example.test"])
                self.bar.showStatus("Working on it…")
                self.takeoverCards["t"] = card
                check("the working pill steps aside for a card", self.bar.frame == nil && self.bar.debugFx.window?.isVisible == false)
                self.closeAllCards()
                check("and comes back after it", self.bar.frame != nil && self.bar.debugFx.window?.isVisible == true)
                self.bar.hide()
                alog("bar stats: \(self.bar.stats.line)")
                alog("selftest: done")
            }
        }
        RunLoop.main.add(timer, forMode: .common)
    }
}
