import AppKit
import SwiftUI

// PLAN risk 3 spike: SwiftUI Liquid Glass in non-activating panels while ANOTHER app is active.
// Four top-center pills for N seconds (arg 1, default 8), none of them key, Timmy never activates:
//   1: .glassEffect(.regular)                       (default: looks "inactive"?)
//   2: same + .environment(\.appearsActive, true)   (SwiftUI says: draw as active)
//   3: same, panel overrides isKeyWindow -> true    (AppKit says: I'm key)
//   4: NSVisualEffectView .hudWindow                (pre-26 fallback)

final class Panel: NSPanel {
    var pretendKey = false
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
    override var isKeyWindow: Bool { pretendKey || super.isKeyWindow }
}

struct Pill: View {
    let label: String
    var forceActive = false
    var body: some View {
        Text(label).font(.system(size: 15, weight: .medium))
            .padding(.horizontal, 22).padding(.vertical, 12)
            .glassEffect(.regular, in: .capsule)
            .modifier(Active(on: forceActive))
    }
}
struct Active: ViewModifier {
    let on: Bool
    func body(content: Content) -> some View {
        if on { content.environment(\.appearsActive, true) } else { content }
    }
}

func makePanel(y: CGFloat, content: NSView, pretendKey: Bool = false) -> Panel {
    let screen = NSScreen.main!
    let f = screen.frame
    let w: CGFloat = 520, h: CGFloat = 56
    let top = f.maxY - screen.safeAreaInsets.top - (NSStatusBar.system.thickness + 8)
    let p = Panel(contentRect: NSRect(x: f.midX - w / 2, y: top - y - h, width: w, height: h),
                  styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    p.pretendKey = pretendKey
    p.isOpaque = false; p.backgroundColor = .clear; p.hasShadow = false
    p.level = .statusBar
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
    p.contentView = content
    return p
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let seconds = Double(CommandLine.arguments.dropFirst().first ?? "8") ?? 8
var panels: [Panel] = []
panels.append(makePanel(y: 0, content: NSHostingView(rootView: Pill(label: "1 · glass, default"))))
panels.append(makePanel(y: 64, content: NSHostingView(rootView: Pill(label: "2 · glass + appearsActive = true", forceActive: true))))
panels.append(makePanel(y: 128, content: NSHostingView(rootView: Pill(label: "3 · glass, panel pretends key")), pretendKey: true))
let v = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: 520, height: 56))
v.material = .hudWindow; v.state = .active; v.blendingMode = .behindWindow
v.wantsLayer = true; v.layer?.cornerRadius = 28; v.layer?.masksToBounds = true
let l2 = NSTextField(labelWithString: "4 · NSVisualEffectView .hudWindow (fallback)")
l2.font = .systemFont(ofSize: 15, weight: .medium); l2.alignment = .center
l2.frame = NSRect(x: 0, y: 17, width: 520, height: 22)
v.addSubview(l2)
panels.append(makePanel(y: 192, content: v))
for p in panels { p.orderFrontRegardless() }
DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
    print("app active=\(NSApp.isActive) key=\(panels.map { $0.isKeyWindow }) front=\(NSWorkspace.shared.frontmostApplication?.localizedName ?? "?")")
}
DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { NSApp.terminate(nil) }
app.run()
