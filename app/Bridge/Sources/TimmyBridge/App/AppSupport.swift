import AppKit
import ServiceManagement

/// Paths the menu-bar side uses (the bridge's own paths stay in `Paths`).
enum AppPaths {
    static let appLog = Paths.logs + "/app.log"
    static let coreLog = Paths.logs + "/core.log"
    static let coreSocket = Paths.run + "/core.sock"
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
        ])
    }

    var mute: Bool { get { d.bool(forKey: "mute") } set { d.set(newValue, forKey: "mute") } }
    var alwaysSilent: Bool { get { d.bool(forKey: "alwaysSilent") } set { d.set(newValue, forKey: "alwaysSilent") } }
    var launchAtLogin: Bool { get { d.bool(forKey: "launchAtLogin") } set { d.set(newValue, forKey: "launchAtLogin") } }
    var onboardingDone: Bool { get { d.bool(forKey: "onboardingDone") } set { d.set(newValue, forKey: "onboardingDone") } }

    var coreDir: String {
        get { Paths.expand(d.string(forKey: "coreDir") ?? "~/timmy/core") }
        set { d.set(newValue, forKey: "coreDir") }
    }

    /// Extra args for `timmy-core serve` (testing only, e.g. "--dry-run").
    var coreServeArgs: [String] {
        (d.string(forKey: "coreServeArgs") ?? "").split(separator: " ").map(String.init)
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
    var voiceDryRun: Bool { d.bool(forKey: "voiceDryRun") }
    var debugDotState: String? { d.string(forKey: "debugDotState") }
    var debugShow: String? { d.string(forKey: "debugShow") }
    var debugMenu: Bool { d.bool(forKey: "debugMenu") }

    /// `defaults read -g com.apple.keyboard.fnState`: 1 = F1-F12 are standard function keys.
    static var fnKeysAreStandard: Bool? {
        guard let g = UserDefaults.standard.persistentDomain(forName: UserDefaults.globalDomain),
              let v = g["com.apple.keyboard.fnState"] else { return nil }
        if let n = v as? NSNumber { return n.boolValue }
        if let b = v as? Bool { return b }
        return nil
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
    let inset = max(menuBar, screen.safeAreaInsets.top, 24)
    return screen.frame.maxY - inset - 8
}

/// Buttons in non-activating panels must work on the first click.
final class FirstClickButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

func makeLabel(_ text: String, size: CGFloat = 13, weight: NSFont.Weight = .regular,
               color: NSColor = .labelColor, wraps: Bool = true) -> NSTextField {
    let l = wraps ? NSTextField(wrappingLabelWithString: text) : NSTextField(labelWithString: text)
    l.font = .systemFont(ofSize: size, weight: weight)
    l.textColor = color
    l.isSelectable = false
    return l
}
