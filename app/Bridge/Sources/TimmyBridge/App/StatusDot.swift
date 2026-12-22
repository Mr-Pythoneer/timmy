import AppKit
import QuartzCore
import TimmyLogic

/// The menu-bar dot (contract §4): Core Animation only, colors resolved for the
/// menu bar's appearance, and no animation at all while idle (zero CPU).
final class DotView: NSView {
    private let dot = CAShapeLayer()
    private let ring = CAShapeLayer()
    private(set) var state: DotState = .idle
    private var built = false
    /// How loud the microphone is right now (0...1): the bar's dot follows the voice instead of pulsing.
    var level: CGFloat? {
        didSet {
            guard let level else { return }
            CATransaction.begin()
            CATransaction.setAnimationDuration(0.08)
            dot.removeAnimation(forKey: "pulse")
            dot.transform = CATransform3DMakeScale(1 + level * 1.1, 1 + level * 1.1, 1)
            CATransaction.commit()
        }
    }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        layer?.addSublayer(ring)
        layer?.addSublayer(dot)
        setAccessibilityElement(false)
    }

    required init?(coder: NSCoder) { fatalError() }

    /// Clicks go to the status button underneath.
    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    override func layout() {
        super.layout()
        apply()
    }

    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        apply()
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        let s = window?.backingScaleFactor ?? 2
        dot.contentsScale = s
        ring.contentsScale = s
    }

    func set(_ s: DotState) {
        guard s != state || !built else { return }
        state = s
        apply()
    }

    private func color(_ c: NSColor) -> CGColor { c.cgColor(for: effectiveAppearance) }

    private func apply() {
        built = true
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        defer { CATransaction.commit() }

        dot.removeAllAnimations()
        ring.removeAllAnimations()
        dot.opacity = 1
        ring.opacity = 0
        dot.transform = CATransform3DIdentity
        ring.transform = CATransform3DIdentity

        let center = CGPoint(x: bounds.midX, y: bounds.midY)
        func circle(_ layer: CAShapeLayer, _ d: CGFloat) {
            layer.bounds = CGRect(x: 0, y: 0, width: d, height: d)
            layer.position = center
            layer.path = CGPath(ellipseIn: layer.bounds.insetBy(dx: 0.75, dy: 0.75), transform: nil)
        }

        let label = NSColor.labelColor
        switch state {
        case .idle:
            circle(dot, 7)
            dot.fillColor = color(label).copy(alpha: 0.5)
            dot.strokeColor = nil
        case .listening:
            circle(dot, 8)
            dot.fillColor = color(.controlAccentColor)
            dot.strokeColor = nil
            dot.add(pulse(from: 1, to: 1.45, duration: 0.35), forKey: "pulse")
        case .thinking:
            circle(dot, 8)
            dot.fillColor = color(label)
            dot.strokeColor = nil
            let a = CABasicAnimation(keyPath: "opacity")
            a.fromValue = 1.0
            a.toValue = 0.3
            a.duration = 1.3
            a.autoreverses = true
            a.repeatCount = .infinity
            a.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            dot.add(a, forKey: "breathe")
        case .acting:
            circle(dot, 6)
            dot.fillColor = color(label)
            dot.strokeColor = nil
            circle(ring, 15)
            ring.fillColor = nil
            ring.strokeColor = color(label)
            ring.lineWidth = 1.3
            ring.opacity = 1
            dot.add(pulse(from: 1, to: 1.25, duration: 0.5), forKey: "pulse")
            let scale = CABasicAnimation(keyPath: "transform.scale")
            scale.fromValue = 0.45
            scale.toValue = 1.0
            let fade = CABasicAnimation(keyPath: "opacity")
            fade.fromValue = 0.9
            fade.toValue = 0.0
            let g = CAAnimationGroup()
            g.animations = [scale, fade]
            g.duration = 1.1
            g.repeatCount = .infinity
            g.timingFunction = CAMediaTimingFunction(name: .easeOut)
            ring.add(g, forKey: "ring")
        case .speaking:
            circle(dot, 8)
            dot.fillColor = color(label)
            dot.strokeColor = nil
            let k = CAKeyframeAnimation(keyPath: "transform.scale")
            k.values = [1.0, 1.45, 0.85, 1.3, 0.95, 1.55, 0.9, 1.2, 1.0]
            k.duration = 1.1
            k.repeatCount = .infinity
            k.calculationMode = .linear
            dot.add(k, forKey: "wave")
        case .needsYou:
            dot.bounds = CGRect(x: 0, y: 0, width: 9, height: 9)
            dot.position = center
            dot.path = CGPath(roundedRect: dot.bounds.insetBy(dx: 0.5, dy: 0.5), cornerWidth: 2.5, cornerHeight: 2.5, transform: nil)
            dot.fillColor = color(.systemOrange)
            dot.strokeColor = nil
            let p = pulse(from: 1, to: 1.3, duration: 0.6)
            let f = CABasicAnimation(keyPath: "opacity")
            f.fromValue = 1.0
            f.toValue = 0.6
            let g = CAAnimationGroup()
            g.animations = [p, f]
            g.duration = 0.6
            g.autoreverses = true
            g.repeatCount = .infinity
            dot.add(g, forKey: "attention")
        case .error:
            circle(dot, 10)
            dot.fillColor = nil
            dot.strokeColor = color(.systemRed)
            dot.lineWidth = 1.8
        }
        if Look.reduceMotion && hasAnimations {      // a slow fade instead of anything that moves
            dot.removeAllAnimations()
            ring.removeAllAnimations()
            ring.opacity = 0
            let f = CABasicAnimation(keyPath: "opacity")
            f.fromValue = 1.0
            f.toValue = 0.45
            f.duration = 1.3
            f.autoreverses = true
            f.repeatCount = .infinity
            dot.add(f, forKey: "breathe")
        }
    }

    private func pulse(from: CGFloat, to: CGFloat, duration: CFTimeInterval) -> CABasicAnimation {
        let a = CABasicAnimation(keyPath: "transform.scale")
        a.fromValue = from
        a.toValue = to
        a.duration = duration
        a.autoreverses = true
        a.repeatCount = .infinity
        a.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
        return a
    }

    /// For the measurement doc: true when no layer has an animation attached.
    var hasAnimations: Bool { !(dot.animationKeys() ?? []).isEmpty || !(ring.animationKeys() ?? []).isEmpty }
}

/// NSStatusItem with the dot; left click → activity panel, right click → menu.
final class StatusItemController: NSObject {
    let item: NSStatusItem
    let dotView: DotView
    var onLeftClick: (() -> Void)?
    var menuProvider: (() -> NSMenu)?

    override init() {
        item = NSStatusBar.system.statusItem(withLength: 24)
        dotView = DotView(frame: NSRect(x: 0, y: 0, width: 24, height: 22))
        super.init()
        if let button = item.button {
            dotView.frame = button.bounds
            dotView.autoresizingMask = [.width, .height]
            button.addSubview(dotView)
            button.target = self
            button.action = #selector(clicked(_:))
            button.sendAction(on: [.leftMouseUp, .rightMouseUp])
            button.setAccessibilityTitle("Timmy")
        }
        item.autosaveName = DebugFlags.isolated ? "TimmyTestDot" : "TimmyDot"
        if DebugFlags.isolated { item.isVisible = false }
        set(.idle)
    }

    func set(_ s: DotState) {
        dotView.set(s)
        item.button?.toolTip = "Timmy · \(s.label)"
        item.button?.setAccessibilityValue(s.label)
    }

    @objc private func clicked(_ sender: NSStatusBarButton) {
        let event = NSApp.currentEvent
        let right = event?.type == .rightMouseUp || event?.modifierFlags.contains(.control) == true
        if right, let menu = menuProvider?() {
            item.menu = menu
            sender.performClick(nil)   // shows the menu anchored to the item
            item.menu = nil
        } else {
            onLeftClick?()
        }
    }
}
