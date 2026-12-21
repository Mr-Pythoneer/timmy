import AppKit

/// `quit_app {bundle_id}`: ask a running app to quit the normal way (NSRunningApplication.terminate(), like ⌘Q:
/// an app with unsaved work still asks). Never force-quits. Needs no Automation permission, unlike an Apple
/// Event "quit". The core uses it to close the apps a task opened (DECISIONS D-37); it decides which.
enum AppsService {
    static func quit(_ p: Params) throws -> JSONObject {
        let bid = try p.requireString("bundle_id")
        guard bid.range(of: #"^[A-Za-z0-9.\-_]+$"#, options: .regularExpression) != nil else {
            throw BridgeError.badRequest("bundle_id looks wrong")
        }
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
