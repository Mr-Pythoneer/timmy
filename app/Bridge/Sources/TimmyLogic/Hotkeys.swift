import Foundation

// Pure hotkey logic (contract §5): combo parsing, the `hotkeys:` config block,
// and a matcher that turns key events into actions. No AppKit/CoreGraphics here,
// so every rule is unit-testable with synthetic events.

/// Modifier keys that matter for matching. Caps Lock and the keypad bit are never part of a combo.
public struct Modifiers: OptionSet, Hashable, CustomStringConvertible {
    public let rawValue: UInt8
    public init(rawValue: UInt8) { self.rawValue = rawValue }

    public static let cmd = Modifiers(rawValue: 1 << 0)
    public static let ctrl = Modifiers(rawValue: 1 << 1)
    public static let opt = Modifiers(rawValue: 1 << 2)
    public static let shift = Modifiers(rawValue: 1 << 3)
    public static let fn = Modifiers(rawValue: 1 << 4)

    /// CGEventFlags bits (kCGEventFlagMask…).
    public static let cgShift: UInt64 = 0x0002_0000
    public static let cgControl: UInt64 = 0x0004_0000
    public static let cgAlternate: UInt64 = 0x0008_0000
    public static let cgCommand: UInt64 = 0x0010_0000
    public static let cgSecondaryFn: UInt64 = 0x0080_0000
    /// Device-dependent bits (NX_DEVICELCMDKEYMASK / NX_DEVICERCMDKEYMASK).
    public static let cgDeviceLeftCmd: UInt64 = 0x08
    public static let cgDeviceRightCmd: UInt64 = 0x10

    public init(cgFlags raw: UInt64) {
        var m: Modifiers = []
        if raw & Modifiers.cgCommand != 0 { m.insert(.cmd) }
        if raw & Modifiers.cgControl != 0 { m.insert(.ctrl) }
        if raw & Modifiers.cgAlternate != 0 { m.insert(.opt) }
        if raw & Modifiers.cgShift != 0 { m.insert(.shift) }
        if raw & Modifiers.cgSecondaryFn != 0 { m.insert(.fn) }
        self = m
    }

    public var cgFlags: UInt64 {
        var raw: UInt64 = 0
        if contains(.cmd) { raw |= Modifiers.cgCommand }
        if contains(.ctrl) { raw |= Modifiers.cgControl }
        if contains(.opt) { raw |= Modifiers.cgAlternate }
        if contains(.shift) { raw |= Modifiers.cgShift }
        if contains(.fn) { raw |= Modifiers.cgSecondaryFn }
        return raw
    }

    /// cmd, ctrl, opt, shift: the modifiers a combo must match exactly.
    public static let main: Modifiers = [.cmd, .ctrl, .opt, .shift]

    public var description: String {
        var parts: [String] = []
        if contains(.ctrl) { parts.append("ctrl") }
        if contains(.opt) { parts.append("opt") }
        if contains(.shift) { parts.append("shift") }
        if contains(.cmd) { parts.append("cmd") }
        if contains(.fn) { parts.append("fn") }
        return parts.joined(separator: "+")
    }
}

/// ANSI US virtual key codes for the names the config may use.
public enum KeyCodes {
    public static let commandLeft: UInt16 = 55
    public static let commandRight: UInt16 = 54
    public static let shiftLeft: UInt16 = 56
    public static let shiftRight: UInt16 = 60
    public static let optLeft: UInt16 = 58
    public static let optRight: UInt16 = 61
    public static let ctrlLeft: UInt16 = 59
    public static let ctrlRight: UInt16 = 62
    public static let fn: UInt16 = 63
    public static let capsLock: UInt16 = 57
    public static let escape: UInt16 = 53

    public static let names: [String: UInt16] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
        "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
        "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35,
        "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
        "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
        "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    ]

    static let aliases: [String: String] = ["esc": "escape", "enter": "return", "spacebar": "space"]

    public static func name(for code: UInt16) -> String? {
        names.first(where: { $0.value == code })?.key
    }

    public static func isModifierKey(_ code: UInt16) -> Bool {
        [commandLeft, commandRight, shiftLeft, shiftRight, optLeft, optRight, ctrlLeft, ctrlRight, fn, capsLock]
            .contains(code)
    }
}

public struct KeyCombo: Equatable, CustomStringConvertible {
    public var keyCode: UInt16
    public var modifiers: Modifiers

    public init(keyCode: UInt16, modifiers: Modifiers) {
        self.keyCode = keyCode
        self.modifiers = modifiers
    }

    /// "cmd+f4", "ctrl+opt+space", "ctrl+alt+escape". Modifiers: cmd ctrl opt|alt shift fn.
    public static func parse(_ text: String) -> KeyCombo? {
        let parts = text.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) }
        guard let last = parts.last, !last.isEmpty else { return nil }
        var mods: Modifiers = []
        for p in parts.dropLast() {
            switch p {
            case "cmd", "command", "⌘": mods.insert(.cmd)
            case "ctrl", "control", "⌃": mods.insert(.ctrl)
            case "opt", "alt", "option", "⌥": mods.insert(.opt)
            case "shift", "⇧": mods.insert(.shift)
            case "fn": mods.insert(.fn)
            default: return nil
            }
        }
        let name = KeyCodes.aliases[last] ?? last
        guard let code = KeyCodes.names[name] else { return nil }
        return KeyCombo(keyCode: code, modifiers: mods)
    }

    /// F-keys (and arrows) always carry the fn flag in real events, so fn is
    /// only compared when the combo asks for it. Caps Lock is ignored.
    public func matches(keyCode code: UInt16, modifiers m: Modifiers) -> Bool {
        guard code == keyCode else { return false }
        guard m.intersection(.main) == modifiers.intersection(.main) else { return false }
        if modifiers.contains(.fn) && !m.contains(.fn) { return false }
        return true
    }

    public var description: String {
        let key = KeyCodes.name(for: keyCode) ?? "key\(keyCode)"
        let mods = modifiers.description
        return mods.isEmpty ? key : "\(mods)+\(key)"
    }

    /// Human form for UI: ⌘F4, ⌃⌥Space.
    public var symbol: String {
        var s = ""
        if modifiers.contains(.fn) { s += "fn " }
        if modifiers.contains(.ctrl) { s += "⌃" }
        if modifiers.contains(.opt) { s += "⌥" }
        if modifiers.contains(.shift) { s += "⇧" }
        if modifiers.contains(.cmd) { s += "⌘" }
        let key = KeyCodes.name(for: keyCode) ?? "?"
        switch key {
        case "space": s += "Space"
        case "escape": s += "Esc"
        case "return": s += "Return"
        default: s += key.uppercased()
        }
        return s
    }
}

/// The `hotkeys:` settings (contract §5).
public struct HotkeyConfig: Equatable {
    public enum TextTrigger: Equatable {
        case doubleTapCmd
        case combo(KeyCombo)
    }

    public var voice: KeyCombo
    public var text: TextTrigger
    public var windowMs: Int
    public var stop: KeyCombo

    public static let defaultVoice = KeyCombo.parse("cmd+f4")!
    public static let fallbackVoice = KeyCombo.parse("ctrl+opt+space")!
    public static let defaultStop = KeyCombo.parse("ctrl+opt+escape")!

    public static let defaults = HotkeyConfig(voice: defaultVoice, text: .doubleTapCmd, windowMs: 350, stop: defaultStop)

    public init(voice: KeyCombo, text: TextTrigger, windowMs: Int, stop: KeyCombo) {
        self.voice = voice
        self.text = text
        self.windowMs = windowMs
        self.stop = stop
    }

    /// The flat `key: value` lines under the top-level `hotkeys:` key of a YAML
    /// file. Not a YAML parser: comments, quotes and blank lines are handled,
    /// nested blocks and lists are not (the block is flat by contract).
    public static func parseBlock(_ yaml: String, key block: String = "hotkeys") -> [String: String] {
        var out: [String: String] = [:]
        var inside = false
        for rawLine in yaml.components(separatedBy: .newlines) {
            let line = stripComment(rawLine)
            if line.trimmingCharacters(in: .whitespaces).isEmpty { continue }
            let indented = line.first == " " || line.first == "\t"
            if !indented {
                let t = line.trimmingCharacters(in: .whitespaces)
                inside = (t == "\(block):")
                continue
            }
            guard inside else { continue }
            let t = line.trimmingCharacters(in: .whitespaces)
            guard let colon = t.firstIndex(of: ":") else { continue }
            let k = t[..<colon].trimmingCharacters(in: .whitespaces)
            var v = t[t.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            if v.count >= 2, let f = v.first, let l = v.last, (f == "\"" && l == "\"") || (f == "'" && l == "'") {
                v = String(v.dropFirst().dropLast())
            }
            if !k.isEmpty && !v.isEmpty { out[k] = v }
        }
        return out
    }

    /// Drop a `#` comment that is not inside quotes.
    static func stripComment(_ line: String) -> String {
        var quote: Character? = nil
        var prev: Character = " "
        for (i, ch) in line.enumerated() {
            if let q = quote {
                if ch == q { quote = nil }
            } else if ch == "\"" || ch == "'" {
                quote = ch
            } else if ch == "#" && (prev == " " || prev == "\t" || i == 0) {
                return String(line.prefix(i))
            }
            prev = ch
        }
        return line
    }

    /// Defaults ← file values ← overrides (UserDefaults from Settings). Bad values
    /// are skipped with a warning, so a typo never leaves Timmy without hotkeys.
    public static func resolve(file: [String: String], overrides: [String: String] = [:]) -> (HotkeyConfig, [String]) {
        var cfg = HotkeyConfig.defaults
        var warnings: [String] = []
        var merged = file
        for (k, v) in overrides { merged[k] = v }

        if let v = merged["voice"] {
            if let c = KeyCombo.parse(v), !KeyCodes.isModifierKey(c.keyCode) {
                cfg.voice = c
            } else {
                warnings.append("hotkeys.voice '\(v)' is not a key combo; using \(defaultVoice)")
            }
        }
        if let v = merged["text"] {
            let n = v.lowercased()
            if n == "double_tap_cmd" || n == "double-tap-cmd" || n == "doubletapcmd" {
                cfg.text = .doubleTapCmd
            } else if let c = KeyCombo.parse(v) {
                cfg.text = .combo(c)
            } else {
                warnings.append("hotkeys.text '\(v)' is neither double_tap_cmd nor a key combo; using double_tap_cmd")
            }
        }
        if let v = merged["window_ms"] {
            if let ms = Int(v), (100...1500).contains(ms) {
                cfg.windowMs = ms
            } else {
                warnings.append("hotkeys.window_ms '\(v)' must be 100-1500; using 350")
            }
        }
        if let v = merged["stop"] {
            if let c = KeyCombo.parse(v) {
                cfg.stop = c
            } else {
                warnings.append("hotkeys.stop '\(v)' is not a key combo; using \(defaultStop)")
            }
        }
        if cfg.voice == cfg.stop {
            warnings.append("voice and stop keys are the same; using \(fallbackVoice) for voice")
            cfg.voice = fallbackVoice
        }
        return (cfg, warnings)
    }
}

/// One keyboard event as the event tap saw it.
public struct KeyEventDesc: Equatable {
    public enum Kind: Equatable { case keyDown, keyUp, flagsChanged }
    public var kind: Kind
    public var keyCode: UInt16
    /// Raw CGEventFlags (device bits included).
    public var flags: UInt64
    public var isRepeat: Bool
    /// Seconds (any monotonic clock).
    public var time: Double

    public init(kind: Kind, keyCode: UInt16, flags: UInt64, isRepeat: Bool = false, time: Double) {
        self.kind = kind
        self.keyCode = keyCode
        self.flags = flags
        self.isRepeat = isRepeat
        self.time = time
    }

    public var modifiers: Modifiers { Modifiers(cgFlags: flags) }
}

public enum HotkeyAction: Equatable {
    case voice, text, stop, escape
}

/// Turns key events into actions. Double-tap ⌘ rule: press-release-press-release
/// of the same Command key, nothing else in between, the second press within
/// `windowMs` of the first, and each press released within `windowMs` (a held
/// Command key is not a tap).
public struct HotkeyMatcher {
    public var config: HotkeyConfig
    /// While Timmy's own text field is key, double-tap ⌘ is ignored (the user is typing to Timmy).
    public var textFieldIsKey = false

    enum TapStage: Equatable {
        case idle
        case down1(key: UInt16, t0: Double)
        case up1(key: UInt16, t0: Double)
        case down2(key: UInt16, t2: Double)
    }

    var stage: TapStage = .idle

    public init(config: HotkeyConfig) { self.config = config }

    var window: Double { Double(config.windowMs) / 1000 }

    public mutating func handle(_ e: KeyEventDesc) -> [HotkeyAction] {
        switch e.kind {
        case .flagsChanged:
            return handleFlags(e)
        case .keyUp:
            return []
        case .keyDown:
            stage = .idle  // any key between taps breaks a double tap
            if e.isRepeat { return [] }
            let m = e.modifiers
            if config.stop.matches(keyCode: e.keyCode, modifiers: m) { return [.stop] }
            if config.voice.matches(keyCode: e.keyCode, modifiers: m) { return [.voice] }
            if case .combo(let c) = config.text, c.matches(keyCode: e.keyCode, modifiers: m) {
                return textFieldIsKey ? [] : [.text]
            }
            if e.keyCode == KeyCodes.escape && m.intersection([.cmd, .ctrl, .opt]).isEmpty {
                return [.escape]
            }
            return []
        }
    }

    /// Is this Command key down after the event? Device bits say which side; a
    /// synthetic event without device bits falls back to the generic cmd flag.
    static func commandIsDown(_ e: KeyEventDesc) -> Bool {
        let deviceBits = e.flags & (Modifiers.cgDeviceLeftCmd | Modifiers.cgDeviceRightCmd)
        if deviceBits != 0 {
            let mine = e.keyCode == KeyCodes.commandLeft ? Modifiers.cgDeviceLeftCmd : Modifiers.cgDeviceRightCmd
            return e.flags & mine != 0
        }
        return e.flags & Modifiers.cgCommand != 0
    }

    mutating func handleFlags(_ e: KeyEventDesc) -> [HotkeyAction] {
        guard case .doubleTapCmd = config.text else { stage = .idle; return [] }
        let isCmd = e.keyCode == KeyCodes.commandLeft || e.keyCode == KeyCodes.commandRight
        guard isCmd else {
            // Caps Lock toggles don't count as "another modifier".
            if e.keyCode != KeyCodes.capsLock { stage = .idle }
            return []
        }
        let down = HotkeyMatcher.commandIsDown(e)
        // Other main modifiers held (shift, ctrl, opt) mean this is a chord, not a tap.
        let others = e.modifiers.intersection([.ctrl, .opt, .shift])
        if !others.isEmpty { stage = .idle; return [] }
        // Both Command keys held at once is not a tap either.
        let bothDevice = e.flags & (Modifiers.cgDeviceLeftCmd | Modifiers.cgDeviceRightCmd)
            == (Modifiers.cgDeviceLeftCmd | Modifiers.cgDeviceRightCmd)
        if bothDevice { stage = .idle; return [] }

        let key = e.keyCode
        let t = e.time
        switch stage {
        case .idle:
            stage = down ? .down1(key: key, t0: t) : .idle
        case .down1(let k, let t0):
            if !down && k == key && t - t0 <= window {
                stage = .up1(key: k, t0: t0)
            } else {
                stage = down ? .down1(key: key, t0: t) : .idle
            }
        case .up1(let k, let t0):
            if down && k == key && t - t0 <= window {
                stage = .down2(key: k, t2: t)
            } else {
                stage = down ? .down1(key: key, t0: t) : .idle
            }
        case .down2(let k, let t2):
            if !down && k == key && t - t2 <= window {
                stage = .idle
                return textFieldIsKey ? [] : [.text]
            }
            stage = down ? .down1(key: key, t0: t) : .idle
        }
        return []
    }
}
