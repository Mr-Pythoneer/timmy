import AppKit
import CoreGraphics
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

/// screenshot {target: "screen"|"window", pid?, window_id?} → {path, w, h, scale, origin, …}
/// PNGs go to ~/.timmy/run/shots/. w/h are pixels; `origin` is the captured
/// area's top-left in global screen points and `scale` is pixels per point, so
/// a pixel (px, py) in the image is the screen point
/// (origin.x + px/scale, origin.y + py/scale), which is what input_click takes.
enum ScreenshotService {
    static func capture(_ p: Params) throws -> JSONObject {
        // Check first: touching SCShareableContent without the grant would prompt.
        guard CGPreflightScreenCaptureAccess() else {
            throw BridgeError.permissionDenied("Screen Recording is not granted to Timmy Bridge "
                + "(System Settings › Privacy & Security › Screen & System Audio Recording)")
        }
        let target = p.string("target") ?? "screen"
        guard target == "screen" || target == "window" else {
            throw BridgeError.badRequest("target must be 'screen' or 'window'")
        }
        var pid: pid_t? = p.int("pid").map { pid_t($0) }
        let windowID: CGWindowID? = p.int("window_id").map { CGWindowID($0) }
        if target == "window" && pid == nil && windowID == nil {
            pid = onMain { NSWorkspace.shared.frontmostApplication?.processIdentifier }
        }
        let wantedPid = pid
        return try runBlocking { try await captureAsync(target: target, pid: wantedPid, windowID: windowID) }
    }

    private static func captureAsync(target: String, pid: pid_t?, windowID: CGWindowID?) async throws -> JSONObject {
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let filter: SCContentFilter
        var extra: JSONObject = [:]

        if target == "screen" {
            let mainID = CGMainDisplayID()
            guard let display = content.displays.first(where: { $0.displayID == mainID }) ?? content.displays.first else {
                throw BridgeError.notFound("no display to capture")
            }
            filter = SCContentFilter(display: display, excludingWindows: [])
            extra["display_id"] = Int(display.displayID)
        } else {
            let wid = windowID ?? frontWindowID(of: pid!)
            guard let wid, let window = content.windows.first(where: { $0.windowID == wid }) else {
                throw BridgeError.notFound(pid.map { "no on-screen window for pid \($0)" }
                    ?? "window \(windowID.map(String.init) ?? "?") is not on screen")
            }
            filter = SCContentFilter(desktopIndependentWindow: window)
            extra["window_id"] = Int(window.windowID)
            extra["pid"] = window.owningApplication.map { Int($0.processID) } ?? NSNull()
            extra["app"] = window.owningApplication?.applicationName ?? NSNull()
            extra["title"] = window.title ?? NSNull()
        }

        let scale = CGFloat(filter.pointPixelScale)
        let rect = filter.contentRect
        let config = SCStreamConfiguration()
        config.width = max(1, Int((rect.width * scale).rounded()))
        config.height = max(1, Int((rect.height * scale).rounded()))
        config.showsCursor = false
        config.captureResolution = .best

        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        let path = try writePNG(image)

        // contentRect is relative to the display for screens; for windows use the window frame.
        var origin = rect.origin
        if target == "screen", let did = extra["display_id"] as? Int {
            origin = CGDisplayBounds(CGDirectDisplayID(did)).origin
        } else if let wid = extra["window_id"] as? Int,
                  let w = content.windows.first(where: { $0.windowID == CGWindowID(wid) }) {
            origin = w.frame.origin
        }

        var result: JSONObject = [
            "path": path,
            "w": image.width,
            "h": image.height,
            "scale": Double(scale),
            "origin": [Double(origin.x), Double(origin.y)],
            "target": target,
        ]
        result.merge(extra) { a, _ in a }
        return result
    }

    /// Front-most normal-layer window of a pid, in z-order (works without Screen Recording).
    private static func frontWindowID(of pid: pid_t) -> CGWindowID? {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                    kCGNullWindowID) as? [[String: Any]] else { return nil }
        for info in list {
            guard (info[kCGWindowOwnerPID as String] as? Int).map(pid_t.init) == pid,
                  (info[kCGWindowLayer as String] as? Int) == 0,
                  let n = info[kCGWindowNumber as String] as? Int else { continue }
            if let b = info[kCGWindowBounds as String] as? [String: Any],
               let w = b["Width"] as? Double, let h = b["Height"] as? Double, w < 2 || h < 2 { continue }
            return CGWindowID(n)
        }
        return nil
    }

    private static func writePNG(_ image: CGImage) throws -> String {
        try Paths.ensurePrivateDir(Paths.shots)
        let f = DateFormatter()
        f.dateFormat = "yyyyMMdd-HHmmss-SSS"
        let path = "\(Paths.shots)/shot-\(f.string(from: Date())).png"
        let url = URL(fileURLWithPath: path)
        guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
            throw BridgeError.internalError("cannot create \(path)")
        }
        CGImageDestinationAddImage(dest, image, nil)
        guard CGImageDestinationFinalize(dest) else { throw BridgeError.internalError("cannot write \(path)") }
        chmod(path, 0o600)
        return path
    }
}
