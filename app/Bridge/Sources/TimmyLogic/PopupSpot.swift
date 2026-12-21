import CoreGraphics
import Foundation

/// Where the user dragged a pop-up (the top bar or a card), relative to its screen, so it lands in the
/// same place on any display: `dx` from the screen's middle, `dy` from its top edge to the pop-up's top.
public struct PopupSpot: Equatable {
    public var dx: CGFloat
    public var dy: CGFloat
    public init(dx: CGFloat, dy: CGFloat) { self.dx = dx; self.dy = dy }

    /// Dropped this close to the usual place: back to the usual place (nil).
    public static let snap: CGFloat = 24

    /// The spot for a pop-up dropped at `frame`. `top` is the usual top edge (under the menu bar).
    public static func from(_ frame: CGRect, screen: CGRect, top: CGFloat) -> PopupSpot? {
        let dx = frame.midX - screen.midX
        if abs(dx) < snap && abs(frame.maxY - top) < snap { return nil }
        return PopupSpot(dx: dx, dy: screen.maxY - frame.maxY)
    }

    /// Frame for a pop-up of `size`: the user's spot, or top center; always fully inside `visible`.
    public static func frame(size: CGSize, spot: PopupSpot?, screen: CGRect, visible: CGRect, top: CGFloat) -> CGRect {
        let x = screen.midX + (spot?.dx ?? 0) - size.width / 2
        let t = spot.map { screen.maxY - $0.dy } ?? top
        return clamp(CGRect(x: x, y: t - size.height, width: size.width, height: size.height), visible: visible, top: top)
    }

    public static func clamp(_ f: CGRect, visible: CGRect, top: CGFloat) -> CGRect {
        var r = f
        r.origin.x = max(visible.minX + 4, min(r.minX, visible.maxX - 4 - r.width)).rounded()
        r.origin.y = min(max(r.minY, visible.minY + 4), top - r.height).rounded()   // the top edge wins if it's too tall
        return r
    }

    /// Move a card clear of the bar: just below it, or above it when there is no room below.
    public static func avoid(_ f: CGRect, bar: CGRect?, visible: CGRect, gap: CGFloat = 10) -> CGRect {
        guard let bar, f.intersects(bar) else { return f }
        var r = f
        r.origin.y = bar.minY - gap - r.height
        if r.minY < visible.minY { r.origin.y = bar.maxY + gap }
        return r
    }
}
