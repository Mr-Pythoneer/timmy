import CoreGraphics
import Foundation

/// One spring-driven number (a width, a height). `response` is roughly the time to arrive; damping below 1
/// overshoots a little. Retargeting keeps the speed, so growing text never makes the bar stutter.
public struct Spring: Equatable {
    public private(set) var value: CGFloat
    public private(set) var velocity: CGFloat = 0
    public var target: CGFloat
    let response: CGFloat
    let damping: CGFloat

    public init(_ value: CGFloat, response: CGFloat = 0.30, damping: CGFloat = 0.88) {
        self.value = value
        self.target = value
        self.response = response
        self.damping = damping
    }

    public var settled: Bool { abs(target - value) < 0.4 && abs(velocity) < 6 }

    /// Advance by `dt` seconds (small fixed substeps: stable even after a dropped frame).
    public mutating func step(_ dt: CGFloat) {
        let w = 2 * CGFloat.pi / response
        var left = min(max(dt, 0), 0.1)
        while left > 0 {
            let h = min(left, 1 / 240)
            velocity += (w * w * (target - value) - 2 * damping * w * velocity) * h
            value += velocity * h
            left -= h
        }
        if settled { value = target; velocity = 0 }
    }
}
