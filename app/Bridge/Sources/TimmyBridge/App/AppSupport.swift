import AppKit
import TimmyLogic
import ServiceManagement

/// Test and debug switches (`-debugAsk …`, `-coreSocket …`). They are read from this launch's own command line only,
/// never from saved settings: otherwise any program could `defaults write` one and Timmy would obey it from then on.
enum LaunchArgs {
    private static let args = UserDefaults.standard.volatileDomain(forName: UserDefaults.argumentDomain)
    static func string(_ key: String) -> String? { args[key] as? String ?? (args[key] as? NSNumber)?.stringValue }
    static func bool(_ key: String) -> Bool { (string(key) as NSString?)?.boolValue ?? false }
    static func double(_ key: String) -> Double { (string(key) as NSString?)?.doubleValue ?? 0 }
}

/// Paths the menu-bar side uses (the bridge's own paths stay in `Paths`).
enum AppPaths {
    static let appLog = Paths.logs + "/app.log"
    static let coreLog = Paths.logs + "/core.log"
    /// `-coreSocket <path>` (testing: a fake core) overrides ~/.timmy/run/core.sock.
    static let coreSocket: String = {
        if let p = LaunchArgs.string("coreSocket"), !p.isEmpty { return Paths.expand(p) }
        return Paths.run + "/core.sock"
    }()
    static var coreSocketOverridden: Bool { coreSocket != Paths.run + "/core.sock" }
    /// `-chatHistory <path>` overrides it; with a `-coreSocket` override (a fake core) the
    /// history goes next to that socket, so test runs never touch the real conversation.
    static let chatHistory: String = {
        if let p = LaunchArgs.string("chatHistory"), !p.isEmpty { return Paths.expand(p) }
        if coreSocketOverridden { return (coreSocket as NSString).deletingLastPathComponent + "/chat.jsonl" }
        return Paths.timmy + "/state/chat.jsonl"
    }()
    static let configYAML = Paths.timmy + "/config.yaml"
}

/// ~/.timmy/logs/app.log: hotkeys, core connection, UI decisions. Never key
/// contents, request text or audio (the event tap sees every keystroke).
let appLogger = Log()
func alog(_ message: String) { appLogger.write(message) }

/// Monotonic seconds, the clock the state machine runs on.
func uptime() -> Double { ProcessInfo.processInfo.systemUptime }

/// UserDefaults-backed settings (io.github.mrpythoneer.timmy).
final class AppSettings {
    private let d = UserDefaults.standard

    init() {
        d.register(defaults: [
            "launchAtLogin": true,
            "mute": false,
            "alwaysSilent": false,
            "onboardingDone": false,
            "coreDir": "~/timmy/core",
            "answerHold": 1.0,
            "phone": false,
        ])
    }

    var mute: Bool { get { d.bool(forKey: "mute") } set { d.set(newValue, forKey: "mute") } }
    var alwaysSilent: Bool { get { d.bool(forKey: "alwaysSilent") } set { d.set(newValue, forKey: "alwaysSilent") } }
    var launchAtLogin: Bool { get { d.bool(forKey: "launchAtLogin") } set { d.set(newValue, forKey: "launchAtLogin") } }
    /// Settings → Phone. Off until you turn it on.
    var phone: Bool { get { d.bool(forKey: "phone") } set { d.set(newValue, forKey: "phone") } }
    var onboardingDone: Bool { get { d.bool(forKey: "onboardingDone") } set { d.set(newValue, forKey: "onboardingDone") } }

    /// How long answers stay on screen (AnswerTiming.choices; 0 = until closed).
    var answerHold: Double { get { d.double(forKey: "answerHold") } set { d.set(newValue, forKey: "answerHold") } }

    var coreDir: String {
        get { Paths.expand(d.string(forKey: "coreDir") ?? "~/timmy/core") }
        set { d.set(newValue, forKey: "coreDir") }
    }

    /// Extra args for `timmy-core serve` (testing only, e.g. "--dry-run").
    var coreServeArgs: [String] {
        (LaunchArgs.string("coreServeArgs") ?? "").split(separator: " ").map(String.init)
    }

    /// Hotkey overrides from Settings (win over ~/.timmy/config.yaml).
    var hotkeyOverrides: [String: String] {
        var out: [String: String] = [:]
        for k in ["voice", "text", "stop", "window_ms"] {
            if let v = d.string(forKey: "hotkey.\(k)"), !v.isEmpty { out[k] = v }
        }
        return out
    }

    func setHotkeyOverride(_ key: String, _ value: String?) {
        if let value { d.set(value, forKey: "hotkey.\(key)") } else { d.removeObject(forKey: "hotkey.\(key)") }
    }

    // Debug / test switches (pass as launch arguments, e.g. `--args -voiceDryRun YES`).
    var voiceDryRun: Bool { LaunchArgs.bool("voiceDryRun") }
    var debugDotState: String? { LaunchArgs.string("debugDotState") }
    var debugShow: String? { LaunchArgs.string("debugShow") }
    var debugMenu: Bool { LaunchArgs.bool("debugMenu") }

    /// `defaults read -g com.apple.keyboard.fnState`: 1 = F1-F12 are standard function keys.
    static var fnKeysAreStandard: Bool? {
        guard let g = UserDefaults.standard.persistentDomain(forName: UserDefaults.globalDomain),
              let v = g["com.apple.keyboard.fnState"] else { return nil }
        if let n = v as? NSNumber { return n.boolValue }
        if let b = v as? Bool { return b }
        return nil
    }
}

/// `uv run --project <coreDir> timmy-core …` (same uv lookup and PATH as the core spawn, contract §2).
enum CoreCLI {
    static var uvPath: String? {
        ["/opt/homebrew/bin/uv", Paths.home + "/.local/bin/uv", "/usr/local/bin/uv"]
            .first(where: { FileManager.default.isExecutableFile(atPath: $0) })
    }

    static var childPath: String { "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:\(Paths.home)/.local/bin" }

    /// Run a short CLI command off the main thread; `done(exitStatus, output)` on main.
    static func run(_ args: [String], coreDir: String, done: @escaping (Int32, String) -> Void) {
        guard let uv = uvPath else { done(-1, "uv not found (looked in /opt/homebrew/bin, ~/.local/bin, /usr/local/bin)"); return }
        DispatchQueue.global(qos: .userInitiated).async {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: uv)
            p.arguments = ["run", "--project", coreDir, "timmy-core"] + args
            p.currentDirectoryURL = URL(fileURLWithPath: coreDir)
            var env = ProcessInfo.processInfo.environment
            env["PATH"] = childPath
            p.environment = env
            let pipe = Pipe()
            p.standardOutput = pipe
            p.standardError = pipe
            p.standardInput = FileHandle.nullDevice
            var out = ""
            var status: Int32 = -1
            do {
                try p.run()
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                out = String(decoding: data, as: UTF8.self)
                status = p.terminationStatus
            } catch {
                out = "could not run timmy-core: \(error.localizedDescription)"
            }
            DispatchQueue.main.async { done(status, out) }
        }
    }
}

/// Launch at login via SMAppService.mainApp (contract §1: on by default).
enum LoginItem {
    static var status: SMAppService.Status { SMAppService.mainApp.status }

    static var statusText: String {
        switch status {
        case .enabled: return "on"
        case .notRegistered: return "off"
        case .requiresApproval: return "waiting for your approval in System Settings › General › Login Items"
        case .notFound: return "not available (app not found)"
        @unknown default: return "unknown"
        }
    }

    /// Only register a copy that lives in an Applications folder, so a build
    /// directory never becomes the login item.
    static var bundleIsInstalled: Bool {
        let p = Bundle.main.bundlePath
        return p.hasPrefix(Paths.home + "/Applications/") || p.hasPrefix("/Applications/")
    }

    @discardableResult
    static func set(_ on: Bool) -> String? {
        do {
            if on {
                guard bundleIsInstalled else { return "not installed in ~/Applications (run app/Bridge/install.sh)" }
                if status != .enabled { try SMAppService.mainApp.register() }
            } else if status == .enabled || status == .requiresApproval {
                try SMAppService.mainApp.unregister()
            }
            return nil
        } catch {
            return error.localizedDescription
        }
    }
}

extension NSColor {
    /// Resolve a dynamic color for a given appearance (layers need CGColors).
    func cgColor(for appearance: NSAppearance) -> CGColor {
        var c: CGColor = cgColor
        appearance.performAsCurrentDrawingAppearance { c = self.cgColor }
        return c
    }
}

/// The screen the user is looking at: the one under the mouse.
func activeScreen() -> NSScreen? {
    let m = NSEvent.mouseLocation
    return NSScreen.screens.first(where: { NSMouseInRect(m, $0.frame, false) }) ?? NSScreen.main ?? NSScreen.screens.first
}

/// Top edge for transient UI: below the menu bar and clear of the notch.
func transientTop(on screen: NSScreen) -> CGFloat {
    let menuBar = screen.frame.maxY - screen.visibleFrame.maxY
    return screen.frame.maxY - PillShape.topInset(menuBar: menuBar, notch: screen.safeAreaInsets.top)
}

/// Buttons in non-activating panels must work on the first click.
final class FirstClickButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

/// Approve-type buttons (Allow, I'm done): only a real click from the HID system
/// counts, and only once the card has been visible for `armDelay`. A synthetic
/// click (Timmy's own bridge `input_click`, a macro, a script) or a click that
/// lands the instant a card pops up under the cursor is ignored, so the agent
/// can never approve its own confirmation.
///
/// Keyboard and accessibility presses are refused too (Phase 7: the panel can
/// become key, and the agent's own `ax_act press` must not reach these buttons):
/// the button never takes focus, `performClick` and `AXPress` do nothing.
final class HumanOnlyButton: NSButton {
    static let armDelay: TimeInterval = 0.8
    var shownAt = Date.distantPast
    var onRejected: ((String) -> Void)?

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override var acceptsFirstResponder: Bool { false }
    override var canBecomeKeyView: Bool { false }

    /// Keyboard (Space, a key equivalent) and code presses come through here. In case
    /// AppKit ever routes a real mouse click through it too, that one still counts.
    override func performClick(_ sender: Any?) {
        if let e = NSApp.currentEvent, e.type == .leftMouseUp || e.type == .leftMouseDown,
           HumanOnlyButton.isHardware(e), Date().timeIntervalSince(shownAt) >= HumanOnlyButton.armDelay {
            super.performClick(sender)
            return
        }
        onRejected?("keyboard or programmatic press")
    }

    /// The event came from real hardware: source state 1 (HID system state) and no sending process. A program can
    /// claim state 1 for a click it makes up, but macOS stamps its process id on it (measured: a real mouse has 0).
    static func isHardware(_ event: NSEvent) -> Bool {
        guard let e = event.cgEvent else { return false }
        return e.getIntegerValueField(.eventSourceStateID) == Int64(CGEventSourceStateID.hidSystemState.rawValue)
            && e.getIntegerValueField(.eventSourceUnixProcessID) == 0
    }

    override func accessibilityPerformPress() -> Bool {
        onRejected?("accessibility press")
        return false
    }

    override func mouseDown(with event: NSEvent) {
        if !HumanOnlyButton.isHardware(event) {
            let state = event.cgEvent?.getIntegerValueField(.eventSourceStateID) ?? -1
            onRejected?("synthetic click (source state \(state))")
            return
        }
        if Date().timeIntervalSince(shownAt) < HumanOnlyButton.armDelay {
            onRejected?(String(format: "click %.2f s after the card appeared", Date().timeIntervalSince(shownAt)))
            return
        }
        super.mouseDown(with: event)
    }
}

func makeLabel(_ text: String, size: CGFloat = 13, weight: NSFont.Weight = .regular,
               color: NSColor = .labelColor, wraps: Bool = true) -> NSTextField {
    let l = wraps ? NSTextField(wrappingLabelWithString: text) : NSTextField(labelWithString: text)
    l.font = .systemFont(ofSize: size, weight: weight)
    l.textColor = color
    l.isSelectable = false
    return l
}
