import AppKit
import TimmyLogic

/// `-debugRenderDots <png path>`: draw the real DotView in every state, on a
/// dark and a light menu-bar background, into one PNG, then keep running.
/// Used for the Phase 6 screenshots when the menu bar itself can't be captured
/// (a full-screen app covered it). Static frames: animations are listed in the label.
enum DebugRender {
    static func renderDots(to path: String) {
        let scale: CGFloat = 4
        let cell = NSSize(width: 120, height: 58)
        let states = DotState.allCases
        let rows: [(String, NSAppearance.Name, NSColor)] = [
            ("dark menu bar", .darkAqua, NSColor(calibratedWhite: 0.16, alpha: 1)),
            ("light menu bar", .aqua, NSColor(calibratedWhite: 0.93, alpha: 1)),
        ]
        let size = NSSize(width: cell.width * CGFloat(states.count), height: cell.height * CGFloat(rows.count))
        guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width * scale), pixelsHigh: Int(size.height * scale),
                                         bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                         colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
              let gctx = NSGraphicsContext(bitmapImageRep: rep) else { return }
        rep.size = size
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = gctx
        let ctx = gctx.cgContext
        ctx.scaleBy(x: scale, y: scale)
        let notes: [DotState: String] = [
            .idle: "static", .listening: "fast pulse", .thinking: "breathes",
            .acting: "pulse + ring", .speaking: "irregular", .needsYou: "amber pulse", .error: "2.5 s, static",
        ]
        for (r, row) in rows.enumerated() {
            let appearance = NSAppearance(named: row.1)!
            let y0 = size.height - CGFloat(r + 1) * cell.height
            row.2.setFill()
            NSRect(x: 0, y: y0, width: size.width, height: cell.height).fill()
            for (i, s) in states.enumerated() {
                let x0 = CGFloat(i) * cell.width
                let v = DotView(frame: NSRect(x: 0, y: 0, width: 24, height: 22))
                v.appearance = appearance
                v.set(s)
                v.layout()
                ctx.saveGState()
                ctx.translateBy(x: x0 + (cell.width - 24 * 1.6) / 2, y: y0 + 22)
                ctx.scaleBy(x: 1.6, y: 1.6)
                v.layer?.render(in: ctx)
                ctx.restoreGState()
                appearance.performAsCurrentDrawingAppearance {
                    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 10, weight: .medium),
                                                                .foregroundColor: NSColor.labelColor]
                    let sub: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 8.5),
                                                              .foregroundColor: NSColor.secondaryLabelColor]
                    let t = NSAttributedString(string: s.label, attributes: attrs)
                    t.draw(at: NSPoint(x: x0 + (cell.width - t.size().width) / 2, y: y0 + 12))
                    let n = NSAttributedString(string: notes[s] ?? "", attributes: sub)
                    n.draw(at: NSPoint(x: x0 + (cell.width - n.size().width) / 2, y: y0 + 2))
                }
            }
        }
        NSGraphicsContext.restoreGraphicsState()
        if let data = rep.representation(using: .png, properties: [:]) {
            try? data.write(to: URL(fileURLWithPath: path))
            alog("debug: rendered dot states to \(path)")
        }
    }
}
