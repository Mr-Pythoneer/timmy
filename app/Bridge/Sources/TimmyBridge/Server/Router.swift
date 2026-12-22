import Foundation

/// Maps method names to services. Every handler is synchronous from the
/// router's point of view and runs on a GCD worker thread.
final class Router: @unchecked Sendable {
    weak var server: SocketServer?
    private let ax = AXService()
    private let input = InputService()

    static let methods = [
        "ping", "permissions", "request_permission", "ax_tree", "ax_act", "screenshot", "ocr",
        "input_click", "input_type", "input_key", "input_scroll", "user_idle_s", "quit_app",
        "activate_app", "calendar_events",
    ]

    func handleLine(_ line: Data) -> Data {
        guard let obj = (try? JSONSerialization.jsonObject(with: line)) as? JSONObject else {
            return Wire.error(id: NSNull(), .badRequest("request is not a JSON object"))
        }
        let id = obj["id"] ?? NSNull()
        if let v = obj["v"] as? Int, v != protocolVersion {
            return Wire.error(id: id, .badRequest("unsupported protocol version \(v), expected \(protocolVersion)"))
        }
        guard let method = obj["method"] as? String else {
            return Wire.error(id: id, .badRequest("missing 'method'"))
        }
        let params: Params
        if obj["params"] == nil || obj["params"] is NSNull {
            params = Params(raw: [:])
        } else if let p = obj["params"] as? JSONObject {
            params = Params(raw: p)
        } else {
            return Wire.error(id: id, .badRequest("'params' must be an object"))
        }

        let started = Date()
        do {
            let result = try dispatch(method, params)
            if method != "ping" && method != "user_idle_s" {
                log("\(method) ok \(Int(Date().timeIntervalSince(started) * 1000))ms")
            }
            return Wire.ok(id: id, result: result)
        } catch let e as BridgeError {
            log("\(method) error \(e.code): \(e.message)")
            return Wire.error(id: id, e)
        } catch {
            log("\(method) internal error: \(error)")
            return Wire.error(id: id, .internalError(String(describing: error)))
        }
    }

    private func dispatch(_ method: String, _ p: Params) throws -> JSONObject {
        switch method {
        case "ping":
            let clients = server?.clientState().active ?? 0
            return [
                "version": BridgeInfo.version,
                "protocol": protocolVersion,
                "pid": Int(getpid()),
                "bundle_id": BridgeInfo.bundleID,
                "bundle_path": Bundle.main.bundlePath,
                "uptime_s": round(Date().timeIntervalSince(BridgeInfo.launchedAt) * 10) / 10,
                "clients": clients,
                "methods": Router.methods,
            ]
        case "permissions":
            return Permissions.status()
        case "request_permission":
            return try Permissions.request(p)
        case "ax_tree":
            return try ax.tree(p)
        case "ax_act":
            return try ax.act(p)
        case "screenshot":
            return try ScreenshotService.capture(p)
        case "ocr":
            return try OCRService.recognize(p)
        case "input_click":
            return try input.click(p)
        case "input_type":
            return try input.type(p)
        case "input_key":
            return try input.key(p)
        case "input_scroll":
            return try input.scroll(p)
        case "activate_app":
            return try AppsService.activate(p)
        case "quit_app":
            return try AppsService.quit(p)
        case "calendar_events":
            return try CalendarService.events(p)
        case "user_idle_s":
            return ["seconds": round(InputService.userIdleSeconds() * 1000) / 1000]
        default:
            throw BridgeError.badRequest("unknown method '\(method)'")
        }
    }
}
