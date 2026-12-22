import AppKit
import TimmyLogic

/// Accessibility display settings, read live. `-debugReduceMotion YES` and `-debugReduceTransparency YES` force them in tests.
enum Look {
    static var reduceMotion: Bool {
        UserDefaults.standard.bool(forKey: "debugReduceMotion") || NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
    }
    static var reduceTransparency: Bool {
        UserDefaults.standard.bool(forKey: "debugReduceTransparency") || NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency
    }
    static var increaseContrast: Bool { NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast }

    /// Laid into the glass so text stays readable over any wallpaper; the glass still refracts around it.
    static let glassTint = NSColor(name: nil) { a in
        let dark = a.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        return dark ? NSColor(white: 0.10, alpha: 0.62) : NSColor(white: 0.98, alpha: 0.62)
    }
}

/// Top-left origin, clipped: contents keep their place while the pill grows around them.
final class PopupContent: NSView {
    override var isFlipped: Bool { true }
}

/// The opaque surface for Reduce Transparency.
private final class SolidSurface: NSView {
    var radius: CGFloat = 20 { didSet { needsDisplay = true } }
    override func draw(_ dirtyRect: NSRect) {
        let p = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: radius, yRadius: radius)
        NSColor.windowBackgroundColor.setFill()
        p.fill()
        (Look.increaseContrast ? NSColor.labelColor : NSColor.separatorColor).setStroke()
        p.stroke()
    }
}

/// The surface of every pop-up: Liquid Glass (opaque with Reduce Transparency), with `content` inside. It reports
/// hover and clicks (hover pauses an answer, a click dismisses it) and drags its window from anywhere except a control.
final class PopupSurface: NSView {
    let content = PopupContent()
    var onHover: ((Bool) -> Void)?
    /// A click that wasn't a drag, in `content` coordinates.
    var onClick: ((NSPoint) -> Void)?
    /// Set to make the window draggable; called when the user lets go.
    var onDropped: (() -> Void)?
    /// Cards only move for a real mouse, so nothing scripted can slide Allow under the pointer.
    var humanDragOnly = false
    /// Gets the scroll wheel, since labels and text belong to the background.
    weak var scroller: NSScrollView?
    var cornerRadius: CGFloat = 20 { didSet { if cornerRadius != oldValue { applyRadius() } } }
    private(set) var isGlass = false
    private(set) var dragging = false
    private var backing: NSView?
    private var grab: (mouse: NSPoint, topLeft: NSPoint)?
    private var area: NSTrackingArea?

    override init(frame: NSRect) {
        super.init(frame: frame)
        content.clipsToBounds = true
        rebuild()
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(displayOptionsChanged),
            name: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil)
    }

    required init?(coder: NSCoder) { fatalError() }

    deinit { NSWorkspace.shared.notificationCenter.removeObserver(self) }

    @objc private func displayOptionsChanged() { rebuild() }

    private func rebuild() {
        (backing as? NSGlassEffectView)?.contentView = nil
        content.removeFromSuperview()
        backing?.removeFromSuperview()
        content.translatesAutoresizingMaskIntoConstraints = true
        content.autoresizingMask = [.width, .height]
        content.frame = bounds
        let v: NSView
        isGlass = !Look.reduceTransparency
        if isGlass {
            let g = NSGlassEffectView(frame: bounds)
            g.style = .regular
            g.tintColor = Look.glassTint
            g.contentView = content
            v = g
        } else {
            v = SolidSurface(frame: bounds)
            v.addSubview(content)
        }
        v.autoresizingMask = [.width, .height]
        addSubview(v)
        backing = v
        applyRadius()
    }

    private func applyRadius() {
        (backing as? NSGlassEffectView)?.cornerRadius = cornerRadius
        (backing as? SolidSurface)?.radius = cornerRadius
        window?.invalidateShadow()
    }

    /// Contents on a flat stand-in for the glass (which only the window server can draw): for layout checks.
    func snapshot(to path: String) {
        layoutSubtreeIfNeeded()
        guard let rep = content.bitmapImageRepForCachingDisplay(in: content.bounds) else { return }
        content.cacheDisplay(in: content.bounds, to: rep)
        let img = NSImage(size: content.bounds.size)
        img.addRepresentation(rep)
        guard let out = content.bitmapImageRepForCachingDisplay(in: content.bounds) else { return }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: out)
        effectiveAppearance.performAsCurrentDrawingAppearance {
            NSColor.windowBackgroundColor.setFill()
            NSBezierPath(roundedRect: content.bounds, xRadius: cornerRadius, yRadius: cornerRadius).fill()
        }
        img.draw(in: content.bounds)
        NSGraphicsContext.restoreGraphicsState()
        try? out.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: path))
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let area { removeTrackingArea(area) }
        let a = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                               owner: self, userInfo: nil)
        addTrackingArea(a)
        area = a
    }

    override func mouseEntered(with event: NSEvent) { onHover?(true) }
    override func mouseExited(with event: NSEvent) { onHover?(false) }
    override func mouseDown(with event: NSEvent) {
        press(at: NSEvent.mouseLocation, movable: !humanDragOnly || HumanOnlyButton.isHardware(event))
    }
    override func mouseDragged(with event: NSEvent) { move(to: NSEvent.mouseLocation) }
    override func mouseUp(with event: NSEvent) { release(at: content.convert(event.locationInWindow, from: nil)) }
    override func scrollWheel(with event: NSEvent) { scroller?.scrollWheel(with: event) }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    /// Everything but a working control belongs to the background, so the whole surface can be grabbed.
    override func hitTest(_ point: NSPoint) -> NSView? {
        guard let v = super.hitTest(point) else { return nil }
        var up: NSView? = v
        while let u = up, u !== self {
            if u is NSButton || u is NSScroller { return v }
            if let t = u as? NSTextField, t.isEditable { return v }
            if let t = u as? NSTextView, t.isEditable || t.isSelectable { return v }
            up = u.superview
        }
        return self
    }

    func press(at p: NSPoint, movable: Bool) {
        dragging = false
        grab = movable ? window.map { (p, NSPoint(x: $0.frame.minX, y: $0.frame.maxY)) } : nil
    }

    func move(to p: NSPoint) {
        guard onDropped != nil, let g = grab, let w = window else { return }
        let dx = p.x - g.mouse.x, dy = p.y - g.mouse.y
        if !dragging && hypot(dx, dy) < 4 { return }      // a click with a shaky hand is still a click
        dragging = true
        w.setFrameTopLeftPoint(NSPoint(x: g.topLeft.x + dx, y: g.topLeft.y + dy))
    }

    func release(at p: NSPoint = .zero) {
        grab = nil
        guard dragging else { onClick?(p); return }
        dragging = false
        onDropped?()
    }
}

func makeTransientPanel(size: NSSize) -> (KeyablePanel, PopupSurface) {
    let panel = KeyablePanel(contentRect: NSRect(origin: .zero, size: size),
                             styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: true)
    panel.isFloatingPanel = true
    panel.level = .statusBar
    panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    panel.hidesOnDeactivate = false
    panel.becomesKeyOnlyIfNeeded = true
    panel.isOpaque = false
    panel.backgroundColor = .clear
    panel.hasShadow = true
    panel.isMovable = false
    panel.animationBehavior = .none      // Popup.fadeIn/fadeOut do it, the same way everywhere
    let fx = PopupSurface(frame: NSRect(origin: .zero, size: size))
    fx.autoresizingMask = [.width, .height]
    panel.contentView = fx
    DebugFlags.conceal(panel)
    return (panel, fx)
}

/// Fades for pop-up windows (a cross-fade is also what Reduce Motion asks for).
enum Popup {
    static func fadeIn(_ w: NSWindow) {
        if !DebugFlags.offscreen && !w.isVisible { w.alphaValue = 0 }
        w.orderFrontRegardless()
        guard !DebugFlags.offscreen else { return }
        fade(w, to: 1)
    }

    /// `stillHidden` is asked when the fade ends: it may have been shown again meanwhile.
    static func fadeOut(_ w: NSWindow, stillHidden: @escaping () -> Bool = { true }) {
        guard w.isVisible, !DebugFlags.offscreen else { w.orderOut(nil); return }
        fade(w, to: 0) { if stillHidden() { w.orderOut(nil) } }
    }

    private static func fade(_ w: NSWindow, to a: CGFloat, done: @escaping () -> Void = {}) {
        NSAnimationContext.runAnimationGroup({ c in
            c.duration = 0.16
            w.animator().alphaValue = a
        }, completionHandler: done)
    }
}
