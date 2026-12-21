import CoreGraphics
import Foundation

/// Synthetic mouse/keyboard input. Every call first checks the post-events
/// grant, then refuses with `user_active` if a real HID event happened in the
/// last 1.5 s (the agent loop pauses instead of fighting the user). Input calls
/// are serialized so two requests can never interleave their events.
final class InputService: @unchecked Sendable {
    static let userActiveWindow: Double = 1.5

    private let lock = NSLock()
    private var lastPostedAt: CFAbsoluteTime = 0
    /// Private state so our own events do not count as the user's.
    private lazy var source: CGEventSource? = CGEventSource(stateID: .privateState)

    /// Seconds since the last keyboard/mouse/trackpad event from the HID system.
    static func userIdleSeconds() -> Double {
        let any = CGEventType(rawValue: UInt32.max)!  // kCGAnyInputEventType
        return CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: any)
    }

    private func preflight() throws {
        guard CGPreflightPostEventAccess() else {
            throw BridgeError.permissionDenied("Timmy Bridge may not post input events "
                + "(grant Accessibility in System Settings › Privacy & Security)")
        }
        let idle = InputService.userIdleSeconds()
        if idle < InputService.userActiveWindow {
            // Our own just-posted events can show up in the HID counters; only
            // treat activity as the user's if it does not line up with our last post.
            let sinceOurs = CFAbsoluteTimeGetCurrent() - lastPostedAt
            if abs(sinceOurs - idle) > 0.3 {
                throw BridgeError.userActive(String(format: "the user used the mouse or keyboard %.1f s ago", idle))
            }
        }
    }

    private func post(_ e: CGEvent?) throws {
        guard let e else { throw BridgeError.internalError("could not create event") }
        e.post(tap: .cghidEventTap)
        lastPostedAt = CFAbsoluteTimeGetCurrent()
    }

    private func serialized<T>(_ body: () throws -> T) throws -> T {
        lock.lock(); defer { lock.unlock() }
        try preflight()
        return try body()
    }

    // MARK: input_click {x, y, button: left|right|middle, count: 1-3}  (global screen points)

    func click(_ p: Params) throws -> JSONObject {
        let x = try p.requireDouble("x")
        let y = try p.requireDouble("y")
        let button = p.string("button") ?? "left"
        let count = min(max(p.int("count") ?? 1, 1), 3)
        let (cgButton, down, up): (CGMouseButton, CGEventType, CGEventType)
        switch button {
        case "left": (cgButton, down, up) = (.left, .leftMouseDown, .leftMouseUp)
        case "right": (cgButton, down, up) = (.right, .rightMouseDown, .rightMouseUp)
        case "middle": (cgButton, down, up) = (.center, .otherMouseDown, .otherMouseUp)
        default: throw BridgeError.badRequest("button must be left, right or middle")
        }
        let point = CGPoint(x: x, y: y)
        return try serialized {
            try post(CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: cgButton))
            usleep(20_000)
            for i in 1...count {
                let d = CGEvent(mouseEventSource: source, mouseType: down, mouseCursorPosition: point, mouseButton: cgButton)
                d?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
                try post(d)
                let u = CGEvent(mouseEventSource: source, mouseType: up, mouseCursorPosition: point, mouseButton: cgButton)
                u?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
                try post(u)
                usleep(30_000)
            }
            return ["done": true, "x": x, "y": y, "button": button, "count": count]
        }
    }

    // MARK: input_type {text}   (\n presses Return, \t presses Tab)

    func type(_ p: Params) throws -> JSONObject {
        let text = try p.requireString("text")
        guard text.count <= 5000 else { throw BridgeError.badRequest("text longer than 5000 characters") }
        return try serialized {
            var pending: [UniChar] = []
            func flush() throws {
                var i = 0
                while i < pending.count {
                    let chunk = Array(pending[i..<min(i + 16, pending.count)])
                    for isDown in [true, false] {
                        let e = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: isDown)
                        e?.flags = []
                        chunk.withUnsafeBufferPointer { e?.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress) }
                        try post(e)
                    }
                    usleep(8_000)
                    i += 16
                }
                pending.removeAll()
            }
            for ch in text {
                if ch == "\n" || ch == "\r\n" || ch == "\t" {
                    try flush()
                    try pressKey(ch == "\t" ? KeyMap.codes["tab"]! : KeyMap.codes["return"]!, flags: [])
                } else {
                    pending.append(contentsOf: Array(String(ch).utf16))
                }
            }
            try flush()
            return ["done": true, "chars": text.count]
        }
    }

    // MARK: input_key {keys: "cmd+shift+4" or a space-separated sequence "cmd+a delete"}

    func key(_ p: Params) throws -> JSONObject {
        let keys = try p.requireString("keys")
        let combos = try KeyMap.parseSequence(keys)
        return try serialized {
            for (code, flags) in combos {
                try pressKey(code, flags: flags)
                usleep(20_000)
            }
            return ["done": true, "keys": keys]
        }
    }

    private func pressKey(_ code: CGKeyCode, flags: CGEventFlags) throws {
        for isDown in [true, false] {
            let e = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: isDown)
            e?.flags = flags
            try post(e)
        }
    }

    // MARK: input_scroll {dx, dy, x?, y?, units: "line"|"pixel"}
    // dy > 0 scrolls DOWN (content moves up), dx > 0 scrolls right, like window.scrollBy.

    func scroll(_ p: Params) throws -> JSONObject {
        let dx = Int32(clamping: p.int("dx") ?? 0)
        let dy = Int32(clamping: p.int("dy") ?? 0)
        guard dx != 0 || dy != 0 else { throw BridgeError.badRequest("dx or dy must be non-zero") }
        let units: CGScrollEventUnit = (p.string("units") ?? "line") == "pixel" ? .pixel : .line
        return try serialized {
            if let x = p.double("x"), let y = p.double("y") {
                try post(CGEvent(mouseEventSource: source, mouseType: .mouseMoved,
                                 mouseCursorPosition: CGPoint(x: x, y: y), mouseButton: .left))
                usleep(20_000)
            }
            try post(CGEvent(scrollWheelEvent2Source: source, units: units, wheelCount: 2,
                             wheel1: -dy, wheel2: -dx, wheel3: 0))
            return ["done": true, "dx": Int(dx), "dy": Int(dy)]
        }
    }
}

enum KeyMap {
    /// ANSI US virtual key codes.
    static let codes: [String: CGKeyCode] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
        "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
        "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31,
        "u": 32, "[": 33, "i": 34, "p": 35, "return": 36, "l": 37, "j": 38, "'": 39, "k": 40,
        ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49,
        "`": 50, "delete": 51, "escape": 53, "keypad_enter": 76,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
        "f9": 101, "f10": 109, "f11": 103, "f12": 111, "f13": 105, "f14": 107, "f15": 113,
        "home": 115, "pageup": 116, "forwarddelete": 117, "end": 119, "pagedown": 121,
        "left": 123, "right": 124, "down": 125, "up": 126,
    ]

    static let aliases: [String: String] = [
        "enter": "return", "ret": "return", "esc": "escape", "backspace": "delete", "bksp": "delete",
        "del": "forwarddelete", "fwddelete": "forwarddelete", "spacebar": "space", " ": "space",
        "pgup": "pageup", "page_up": "pageup", "pgdn": "pagedown", "page_down": "pagedown",
        "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
        "minus": "-", "equal": "=", "equals": "=", "comma": ",", "period": ".", "dot": ".",
        "slash": "/", "backslash": "\\", "semicolon": ";", "quote": "'", "grave": "`",
        "backtick": "`", "leftbracket": "[", "rightbracket": "]",
    ]

    static let modifiers: [String: CGEventFlags] = [
        "cmd": .maskCommand, "command": .maskCommand, "meta": .maskCommand, "super": .maskCommand, "⌘": .maskCommand,
        "shift": .maskShift, "⇧": .maskShift,
        "alt": .maskAlternate, "option": .maskAlternate, "opt": .maskAlternate, "⌥": .maskAlternate,
        "ctrl": .maskControl, "control": .maskControl, "⌃": .maskControl,
        "fn": .maskSecondaryFn,
    ]

    /// "cmd+shift+4" → (code of 4, [cmd, shift]). "cmd++" means cmd plus the "+" key (shift+=).
    static func parse(_ combo: String) throws -> (CGKeyCode, CGEventFlags) {
        var parts = combo.lowercased().split(separator: "+", omittingEmptySubsequences: false).map(String.init)
        if combo.hasSuffix("++") || combo == "+" {
            parts = parts.filter { !$0.isEmpty } + ["plus"]
        }
        guard let last = parts.last, !last.isEmpty else { throw BridgeError.badRequest("empty key in '\(combo)'") }
        var flags: CGEventFlags = []
        for m in parts.dropLast() {
            guard let f = modifiers[m] else { throw BridgeError.badRequest("unknown modifier '\(m)' in '\(combo)'") }
            flags.insert(f)
        }
        var name = last
        if name == "plus" { name = "="; flags.insert(.maskShift) }
        name = aliases[name] ?? name
        guard let code = codes[name] else {
            throw BridgeError.badRequest("unknown key '\(last)' in '\(combo)'")
        }
        return (code, flags)
    }

    static func parseSequence(_ keys: String) throws -> [(CGKeyCode, CGEventFlags)] {
        let combos = keys.split(whereSeparator: { $0 == " " }).map(String.init)
        guard !combos.isEmpty else { throw BridgeError.badRequest("keys is empty") }
        guard combos.count <= 50 else { throw BridgeError.badRequest("at most 50 key combos per call") }
        return try combos.map(parse)
    }
}
