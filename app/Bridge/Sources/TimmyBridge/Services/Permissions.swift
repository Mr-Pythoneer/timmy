import AppKit
import ApplicationServices
import AVFoundation
import CoreGraphics

/// TCC status and requests. `status()` must never prompt: it is polled freely.
/// `request(_:)` is only called when the user asks for it.
enum Permissions {
    static var accessibility: Bool { AXIsProcessTrusted() }
    static var screenRecording: Bool { CGPreflightScreenCaptureAccess() }
    static var inputMonitoring: Bool { CGPreflightListenEventAccess() }
    /// Posting synthetic events is covered by the Accessibility grant on current macOS.
    static var postEvents: Bool { CGPreflightPostEventAccess() }

    static var microphone: String {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return "granted"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "not_determined"
        @unknown default: return "unknown"
        }
    }

    static func status() -> JSONObject {
        [
            "accessibility": accessibility,
            "screen_recording": screenRecording,
            "input_monitoring": inputMonitoring,
            "post_events": postEvents,
            "microphone": microphone,
            "calendars": CalendarService.status,
            "automation_note": "Automation (Apple Events) is granted per target app the first time "
                + "Timmy scripts it; it cannot be checked without prompting.",
        ]
    }

    static let settingsPanes: [String: String] = [
        "accessibility": "Privacy_Accessibility",
        "post_events": "Privacy_Accessibility",
        "screen_recording": "Privacy_ScreenCapture",
        "input_monitoring": "Privacy_ListenEvent",
        "microphone": "Privacy_Microphone",
        "automation": "Privacy_Automation",
        "calendars": "Privacy_Calendars",
    ]

    /// params: kind (accessibility|screen_recording|input_monitoring|post_events|microphone|automation),
    ///         mode ("prompt" default, or "settings" to open the System Settings pane directly).
    /// macOS shows each system prompt only once; if the user dismissed it, use mode="settings".
    static func request(_ p: Params) throws -> JSONObject {
        let kind = try p.requireString("kind")
        guard let pane = settingsPanes[kind] else {
            throw BridgeError.badRequest("unknown permission kind '\(kind)'; expected one of "
                + settingsPanes.keys.sorted().joined(separator: ", "))
        }
        let mode = p.string("mode") ?? "prompt"
        guard mode == "prompt" || mode == "settings" else {
            throw BridgeError.badRequest("mode must be 'prompt' or 'settings'")
        }

        let already: Bool? = {
            switch kind {
            case "accessibility": return accessibility
            case "post_events": return postEvents
            case "screen_recording": return screenRecording
            case "input_monitoring": return inputMonitoring
            case "microphone": return microphone == "granted"
            case "calendars": return CalendarService.status == "granted"
            default: return nil
            }
        }()
        if already == true {
            return ["kind": kind, "granted": true, "prompted": false, "opened_settings": false]
        }

        if mode == "settings" || kind == "automation" || kind == "calendars" {      // calendar_events asks by itself
            openSettings(pane)
            return ["kind": kind, "granted": false, "prompted": false, "opened_settings": true]
        }

        log("request_permission \(kind) (prompt)")
        switch kind {
        case "accessibility":
            let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(opts)
        case "post_events":
            _ = CGRequestPostEventAccess()
        case "screen_recording":
            _ = CGRequestScreenCaptureAccess()
        case "input_monitoring":
            _ = CGRequestListenEventAccess()
        case "microphone":
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                log("microphone request answered: \(granted)")
            }
        default:
            break
        }
        return ["kind": kind, "granted": false, "prompted": true, "opened_settings": false,
                "note": "Grant it in System Settings › Privacy & Security; screen recording and input "
                    + "monitoring take effect after Timmy Bridge restarts."]
    }

    static func openSettings(_ pane: String) {
        guard let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") else { return }
        log("opening System Settings pane \(pane)")
        DispatchQueue.main.async { NSWorkspace.shared.open(url) }
    }
}
