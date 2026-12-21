import AppKit
import ApplicationServices

/// `quit_app {bundle_id}`: ask a running app to quit the normal way (NSRunningApplication.terminate(), like ⌘Q:
/// an app with unsaved work still asks). Never force-quits. Needs no Automation permission, unlike an Apple
/// Event "quit". The core uses it to close the apps a task opened (DECISIONS D-37); it decides which.
enum AppsService {
    private static func bundleID(_ p: Params) throws -> String {
        let bid = try p.requireString("bundle_id")
        guard bid.range(of: #"^[A-Za-z0-9.\-_]+$"#, options: .regularExpression) != nil else {
            throw BridgeError.badRequest("bundle_id looks wrong")
        }
        return bid
    }

    /// `activate_app {bundle_id}`: bring a running app forward (DECISIONS D-39: give the user's app back its place,
    /// or get an app in front before typing). Through Accessibility, because macOS may ignore activate() from an
    /// app that isn't in front itself; activate() is the fallback. Never launches anything.
    static func activate(_ p: Params) throws -> JSONObject {
        let bid = try bundleID(p)
        guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
            .first(where: { $0.activationPolicy == .regular }) else {
            throw BridgeError.notFound("\(bid) isn't running")
        }
        let el = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(el, 1)
        var ok = AXUIElementSetAttributeValue(el, kAXFrontmostAttribute as CFString, kCFBooleanTrue) == .success
        if !ok { ok = DispatchQueue.main.sync(execute: { app.activate() }) }
        return ["bundle_id": bid, "asked": ok]
    }

    static func quit(_ p: Params) throws -> JSONObject {
        let bid = try bundleID(p)
        if bid == Bundle.main.bundleIdentifier {
            throw BridgeError.badRequest("Timmy doesn't quit itself this way")
        }
        let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
        var asked = 0
        for app in apps where app.activationPolicy == .regular {
            if DispatchQueue.main.sync(execute: { app.terminate() }) { asked += 1 }
        }
        log("quit_app \(bid): running=\(apps.count) asked=\(asked)")
        return ["bundle_id": bid, "running": apps.count, "asked": asked]
    }
}
