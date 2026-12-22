import AppKit
import ScreenCaptureKit
import TimmyLogic

/// `-debugShow glass -debugSnapshot DIR` (hidden copy): the real bar and cards on the real glass, over difficult
/// backgrounds. Only the window server can draw glass, so they sit in a window behind the wallpaper, where nobody
/// sees them, and that one window is captured. Logs the contrast of the text it finds (WCAG asks for 4.5).
final class GlassTest {
    private let window: NSWindow
    private let back = Backdrop()
    private let dir: String
    private let size = NSSize(width: 640, height: 300)

    init(dir: String) {
        self.dir = dir
        window = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopWindow)) - 10)
        window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        window.ignoresMouseEvents = true
        window.contentView = back
        if let s = NSScreen.main { window.setFrameOrigin(NSPoint(x: s.frame.midX - size.width / 2, y: s.frame.midY)) }
        window.orderBack(nil)
    }

    @MainActor func shoot(_ surface: PopupSurface, name: String) async {
        let home = surface.window
        surface.removeFromSuperview()
        surface.autoresizingMask = []
        let s = surface.frame.size
        surface.setFrameOrigin(NSPoint(x: (size.width - s.width) / 2, y: (size.height - s.height) / 2))
        back.addSubview(surface)
        for dark in [true, false] {
            window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
            for kind in Backdrop.Kind.allCases {
                back.kind = kind
                try? await Task.sleep(for: .milliseconds(450))
                guard let img = await capture() else { alog("glass: could not capture the test window"); continue }
                let label = "\(name)-\(dark ? "dark" : "light")-\(kind)"
                let rep = NSBitmapImageRep(cgImage: img)
                try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: "\(dir)/\(label).png"))
                let text = surface.content.convert(surface.content.bounds.insetBy(dx: 40, dy: 9), to: back)
                alog(String(format: "glass: %@ contrast=%.1f", label, GlassTest.contrast(rep, in: text, scale: CGFloat(img.width) / size.width)))
            }
        }
        surface.removeFromSuperview()
        surface.autoresizingMask = [.width, .height]
        home?.contentView = surface
    }

    func close() { window.orderOut(nil) }

    @MainActor private func capture() async -> CGImage? {
        guard CGPreflightScreenCaptureAccess(),
              let c = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false),
              let w = c.windows.first(where: { $0.windowID == CGWindowID(window.windowNumber) }) else { return nil }
        let cfg = SCStreamConfiguration()
        cfg.width = Int(size.width * 2)
        cfg.height = Int(size.height * 2)
        cfg.showsCursor = false
        return try? await SCScreenshotManager.captureImage(contentFilter: SCContentFilter(desktopIndependentWindow: w), configuration: cfg)
    }

    /// Text against what is right around it: per 24 px tile, the ink (the extreme that is rarer) over the tile's
    /// median. Returns the weakest tile that has text in it, ignoring the bottom tenth (thin strokes, tile edges).
    static func contrast(_ rep: NSBitmapImageRep, in r: NSRect, scale: CGFloat) -> Double {
        func lum(_ x: Int, _ y: Int) -> Double {
            guard let c = rep.colorAt(x: x, y: y)?.usingColorSpace(.sRGB) else { return 0 }
            func f(_ v: CGFloat) -> Double { let v = Double(v); return v <= 0.04045 ? v / 12.92 : pow((v + 0.055) / 1.055, 2.4) }
            return 0.2126 * f(c.redComponent) + 0.7152 * f(c.greenComponent) + 0.0722 * f(c.blueComponent)
        }
        let x0 = Int(r.minX * scale), x1 = Int(r.maxX * scale), y0 = Int((CGFloat(rep.pixelsHigh) / scale - r.maxY) * scale)
        let y1 = y0 + Int(r.height * scale), tile = 24
        var found: [Double] = []
        for ty in stride(from: y0, to: y1 - tile, by: tile) {
            for tx in stride(from: x0, to: x1 - tile, by: tile) {
                var l: [Double] = []
                for y in ty..<(ty + tile) { for x in tx..<(tx + tile) { l.append(lum(x, y)) } }
                l.sort()
                let mid = l[l.count / 2], ink = abs(l[l.count - 6] - mid) > abs(l[5] - mid) ? l[l.count - 6] : l[5]
                let c = (max(ink, mid) + 0.05) / (min(ink, mid) + 0.05)
                if c > 1.6 { found.append(c) }
            }
        }
        found.sort()
        return found.isEmpty ? 0 : found[found.count / 10]
    }
}

final class Backdrop: NSView {
    enum Kind: CaseIterable { case white, black, stripes, photo }
    var kind: Kind = .white { didSet { needsDisplay = true } }

    override func draw(_ dirtyRect: NSRect) {
        switch kind {
        case .white: NSColor.white.setFill(); bounds.fill()
        case .black: NSColor.black.setFill(); bounds.fill()
        case .stripes:
            for i in 0..<Int(bounds.width / 20 + 1) {
                (i % 2 == 0 ? NSColor.white : .black).setFill()
                NSRect(x: CGFloat(i) * 20, y: 0, width: 20, height: bounds.height).fill()
            }
        case .photo:      // sky, sun, hills and some page text: bright, dark and busy at once
            NSGradient(colors: [NSColor(srgbRed: 0.98, green: 0.75, blue: 0.45, alpha: 1), NSColor(srgbRed: 0.35, green: 0.6, blue: 0.9, alpha: 1)])?
                .draw(in: bounds, angle: 90)
            NSColor(srgbRed: 1, green: 0.95, blue: 0.7, alpha: 1).setFill()
            NSBezierPath(ovalIn: NSRect(x: 400, y: 150, width: 90, height: 90)).fill()
            for (i, c) in [NSColor(srgbRed: 0.2, green: 0.45, blue: 0.3, alpha: 1), NSColor(srgbRed: 0.08, green: 0.2, blue: 0.15, alpha: 1)].enumerated() {
                c.setFill()
                let p = NSBezierPath()
                p.move(to: .zero)
                for x in stride(from: 0.0, through: Double(bounds.width), by: 8) {
                    p.line(to: NSPoint(x: x, y: 130 - Double(i) * 45 + 35 * sin(x / (70 + Double(i) * 30) + Double(i))))
                }
                p.line(to: NSPoint(x: bounds.width, y: 0))
                p.fill()
            }
            for i in 0..<9 {
                ("Some other window's text, line \(i), right behind the bar" as NSString).draw(
                    at: NSPoint(x: 20, y: 20 + CGFloat(i) * 30), withAttributes: [.font: NSFont.systemFont(ofSize: 17), .foregroundColor: NSColor.black])
            }
        }
    }
}

/// Records the hidden copy's real pop-ups: they and a backdrop sit behind the wallpaper, and only they are filmed.
final class Stage: NSObject, SCRecordingOutputDelegate {
    static func level(_ n: Int) -> NSWindow.Level { NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopWindow)) - 10 + n) }

    private let window: NSWindow
    private var stream: SCStream?

    override init() {
        let s = activeScreen()?.frame ?? .zero
        let top = activeScreen().map(transientTop(on:)) ?? 0
        window = NSWindow(contentRect: NSRect(x: s.midX - 320, y: top - 280, width: 640, height: 300), styleMask: [.borderless],
                          backing: .buffered, defer: false)
        super.init()
        window.isReleasedWhenClosed = false
        window.level = Stage.level(0)
        window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        window.ignoresMouseEvents = true
        let b = Backdrop()
        b.kind = .photo
        window.contentView = b
        window.orderBack(nil)
    }

    /// Films our windows (as they come and go) for `seconds`.
    @MainActor func record(to path: String, seconds: Double) async {
        do {
            let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let screen = window.screen, let number = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber,
                  let display = c.displays.first(where: { $0.displayID == number.uint32Value }),
                  let me = c.applications.first(where: { $0.processID == getpid() }) else { return alog("stage: no display to film") }
            let cfg = SCStreamConfiguration()
            let f = window.frame
            cfg.sourceRect = CGRect(x: f.minX - screen.frame.minX, y: screen.frame.maxY - f.maxY, width: f.width, height: f.height)
            cfg.width = Int(f.width * 2)
            cfg.height = Int(f.height * 2)
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: 60)
            cfg.showsCursor = false
            let st = SCStream(filter: SCContentFilter(display: display, including: [me], exceptingWindows: []), configuration: cfg, delegate: nil)
            let out = SCRecordingOutputConfiguration()
            out.outputURL = URL(fileURLWithPath: path)
            try st.addRecordingOutput(SCRecordingOutput(configuration: out, delegate: self))
            try await st.startCapture()
            stream = st
            alog("stage: recording")
            try await Task.sleep(for: .seconds(seconds))
            try await st.stopCapture()
            alog("stage: recorded")
        } catch {
            alog("stage: \(error.localizedDescription)")
        }
    }
}
