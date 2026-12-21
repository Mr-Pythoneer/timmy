import XCTest
@testable import TimmyLogic

/// Synthetic events, as the event tap would describe them.
private enum K {
    static let cmdL = KeyCodes.commandLeft
    static let cmdR = KeyCodes.commandRight
    static let cmdFlag = Modifiers.cgCommand
    static let lDev = Modifiers.cgDeviceLeftCmd
    static let rDev = Modifiers.cgDeviceRightCmd
    static let fnFlag = Modifiers.cgSecondaryFn

    static func cmdDown(_ t: Double, right: Bool = false) -> KeyEventDesc {
        KeyEventDesc(kind: .flagsChanged, keyCode: right ? cmdR : cmdL, flags: cmdFlag | (right ? rDev : lDev), time: t)
    }
    static func cmdUp(_ t: Double, right: Bool = false) -> KeyEventDesc {
        KeyEventDesc(kind: .flagsChanged, keyCode: right ? cmdR : cmdL, flags: 0, time: t)
    }
    static func key(_ name: String, _ flags: UInt64 = 0, _ t: Double, repeat r: Bool = false) -> KeyEventDesc {
        KeyEventDesc(kind: .keyDown, keyCode: KeyCodes.names[name]!, flags: flags, isRepeat: r, time: t)
    }
    static func keyUp(_ name: String, _ flags: UInt64 = 0, _ t: Double) -> KeyEventDesc {
        KeyEventDesc(kind: .keyUp, keyCode: KeyCodes.names[name]!, flags: flags, time: t)
    }
}

final class KeyComboTests: XCTestCase {
    func testParse() {
        XCTAssertEqual(KeyCombo.parse("cmd+f4"), KeyCombo(keyCode: 118, modifiers: [.cmd]))
        XCTAssertEqual(KeyCombo.parse("ctrl+opt+space"), KeyCombo(keyCode: 49, modifiers: [.ctrl, .opt]))
        XCTAssertEqual(KeyCombo.parse("ctrl+alt+escape"), KeyCombo(keyCode: 53, modifiers: [.ctrl, .opt]))
        XCTAssertEqual(KeyCombo.parse("Ctrl+Opt+Esc"), KeyCombo(keyCode: 53, modifiers: [.ctrl, .opt]))
        XCTAssertEqual(KeyCombo.parse("fn+shift+k"), KeyCombo(keyCode: 40, modifiers: [.fn, .shift]))
        XCTAssertEqual(KeyCombo.parse("f12"), KeyCombo(keyCode: 111, modifiers: []))
        XCTAssertNil(KeyCombo.parse("hyper+f4"))
        XCTAssertNil(KeyCombo.parse("cmd+f13x"))
        XCTAssertNil(KeyCombo.parse(""))
        XCTAssertNil(KeyCombo.parse("cmd+"))
    }

    func testDescriptionRoundTrip() {
        for s in ["cmd+f4", "ctrl+opt+space", "ctrl+opt+escape", "cmd+f5", "shift+cmd+k"] {
            let c = KeyCombo.parse(s)!
            XCTAssertEqual(KeyCombo.parse(c.description), c, s)
        }
        XCTAssertEqual(KeyCombo.parse("cmd+f4")!.symbol, "⌘F4")
        XCTAssertEqual(KeyCombo.parse("ctrl+opt+space")!.symbol, "⌃⌥Space")
    }

    func testFnFlagIgnoredUnlessAsked() {
        let c = KeyCombo.parse("cmd+f4")!
        // A real F4 press carries the fn flag; it must still match.
        XCTAssertTrue(c.matches(keyCode: 118, modifiers: [.cmd, .fn]))
        XCTAssertTrue(c.matches(keyCode: 118, modifiers: [.cmd]))
        XCTAssertFalse(c.matches(keyCode: 118, modifiers: [.cmd, .shift]))
        XCTAssertFalse(c.matches(keyCode: 118, modifiers: []))
        XCTAssertFalse(c.matches(keyCode: 96, modifiers: [.cmd]))
        let f = KeyCombo.parse("fn+cmd+f4")!
        XCTAssertFalse(f.matches(keyCode: 118, modifiers: [.cmd]))
        XCTAssertTrue(f.matches(keyCode: 118, modifiers: [.cmd, .fn]))
    }
}

final class HotkeyConfigTests: XCTestCase {
    let yaml = """
    # Timmy config
    models:
      chat: lfm  # comment
    hotkeys:
      voice: "ctrl+opt+space"   # spoken requests
      text: double_tap_cmd
      window_ms: 400
      stop: 'ctrl+opt+escape'
      # nested comment
    voice:
      speak: true
      stop: cmd+f9
    """

    func testParseBlock() {
        let b = HotkeyConfig.parseBlock(yaml)
        XCTAssertEqual(b, ["voice": "ctrl+opt+space", "text": "double_tap_cmd", "window_ms": "400", "stop": "ctrl+opt+escape"])
    }

    func testNoBlock() {
        XCTAssertEqual(HotkeyConfig.parseBlock("models:\n  a: b\n"), [:])
        XCTAssertEqual(HotkeyConfig.parseBlock(""), [:])
    }

    func testHashInsideQuotesIsKept() {
        let b = HotkeyConfig.parseBlock("hotkeys:\n  voice: \"cmd+f4\" # x\n  note: \"a # b\"\n")
        XCTAssertEqual(b["voice"], "cmd+f4")
        XCTAssertEqual(b["note"], "a # b")
    }

    func testResolveDefaults() {
        let (cfg, warnings) = HotkeyConfig.resolve(file: [:])
        XCTAssertEqual(cfg, HotkeyConfig.defaults)
        XCTAssertEqual(cfg.voice.description, "cmd+f4")
        XCTAssertEqual(cfg.stop.description, "ctrl+opt+escape")
        XCTAssertEqual(cfg.windowMs, 350)
        XCTAssertTrue(warnings.isEmpty)
    }

    func testResolveFileThenOverrides() {
        let (cfg, w) = HotkeyConfig.resolve(file: HotkeyConfig.parseBlock(yaml), overrides: ["voice": "cmd+f5"])
        XCTAssertEqual(cfg.voice, KeyCombo.parse("cmd+f5"))
        XCTAssertEqual(cfg.windowMs, 400)
        XCTAssertEqual(cfg.text, .doubleTapCmd)
        XCTAssertTrue(w.isEmpty)
    }

    func testBadValuesFallBackWithWarnings() {
        let (cfg, w) = HotkeyConfig.resolve(file: ["voice": "hyper+x", "window_ms": "9", "text": "triple", "stop": "??"])
        XCTAssertEqual(cfg, HotkeyConfig.defaults)
        XCTAssertEqual(w.count, 4)
    }

    func testVoiceEqualToStopUsesFallback() {
        let (cfg, w) = HotkeyConfig.resolve(file: ["voice": "ctrl+opt+escape"])
        XCTAssertEqual(cfg.voice, HotkeyConfig.fallbackVoice)
        XCTAssertEqual(w.count, 1)
    }

    func testTextAsCombo() {
        let (cfg, _) = HotkeyConfig.resolve(file: ["text": "ctrl+opt+t"])
        XCTAssertEqual(cfg.text, .combo(KeyCombo.parse("ctrl+opt+t")!))
    }
}

final class HotkeyMatcherTests: XCTestCase {
    func matcher(_ cfg: HotkeyConfig = .defaults) -> HotkeyMatcher { HotkeyMatcher(config: cfg) }

    func run(_ m: inout HotkeyMatcher, _ events: [KeyEventDesc]) -> [HotkeyAction] {
        events.flatMap { m.handle($0) }
    }

    func testDoubleTapLeftCmd() {
        var m = matcher()
        let a = run(&m, [K.cmdDown(0), K.cmdUp(0.06), K.cmdDown(0.15), K.cmdUp(0.21)])
        XCTAssertEqual(a, [.text])
    }

    func testDoubleTapRightCmd() {
        var m = matcher()
        let a = run(&m, [K.cmdDown(0, right: true), K.cmdUp(0.05, right: true),
                         K.cmdDown(0.12, right: true), K.cmdUp(0.18, right: true)])
        XCTAssertEqual(a, [.text])
    }

    func testSyntheticEventsWithoutDeviceBits() {
        var m = matcher()
        let down = { (t: Double) in KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: K.cmdFlag, time: t) }
        let up = { (t: Double) in KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: 0, time: t) }
        XCTAssertEqual(run(&m, [down(0), up(0.05), down(0.1), up(0.15)]), [.text])
    }

    func testLeftThenRightIsNotADoubleTap() {
        var m = matcher()
        let a = run(&m, [K.cmdDown(0), K.cmdUp(0.05), K.cmdDown(0.12, right: true), K.cmdUp(0.18, right: true)])
        XCTAssertEqual(a, [])
    }

    func testTooSlowSecondPress() {
        var m = matcher()
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.1), K.cmdDown(0.36), K.cmdUp(0.4)]), [])
    }

    func testSlowFirstThenFastPairStillCounts() {
        // A slow first tap is discarded, but it can be the start of a new pair.
        var m = matcher()
        let a = run(&m, [K.cmdDown(0), K.cmdUp(0.1), K.cmdDown(0.5), K.cmdUp(0.55), K.cmdDown(0.65), K.cmdUp(0.7)])
        XCTAssertEqual(a, [.text])
    }

    func testHeldCommandIsNotATap() {
        var m = matcher()
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.5), K.cmdDown(0.6), K.cmdUp(0.65)]), [])
    }

    func testHeldSecondPressIsNotATap() {
        var m = matcher()
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.05), K.cmdDown(0.1), K.cmdUp(0.9)]), [])
    }

    func testKeyInBetweenBreaksIt() {
        var m = matcher()
        // ⌘C then ⌘ quickly: copy, not a double tap.
        let a = run(&m, [K.cmdDown(0), K.key("c", K.cmdFlag | K.lDev, 0.03), K.keyUp("c", K.cmdFlag | K.lDev, 0.05),
                         K.cmdUp(0.07), K.cmdDown(0.12), K.cmdUp(0.17)])
        XCTAssertEqual(a, [])
    }

    func testOtherModifierBreaksIt() {
        var m = matcher()
        let shiftDown = KeyEventDesc(kind: .flagsChanged, keyCode: KeyCodes.shiftLeft, flags: Modifiers.cgShift, time: 0.08)
        let shiftUp = KeyEventDesc(kind: .flagsChanged, keyCode: KeyCodes.shiftLeft, flags: 0, time: 0.09)
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.05), shiftDown, shiftUp, K.cmdDown(0.12), K.cmdUp(0.17)]), [])
    }

    func testCommandWithShiftHeldIsNotATap() {
        var m = matcher()
        let f = K.cmdFlag | K.lDev | Modifiers.cgShift
        let a = run(&m, [KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: f, time: 0),
                         KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: Modifiers.cgShift, time: 0.05),
                         KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: f, time: 0.1),
                         KeyEventDesc(kind: .flagsChanged, keyCode: K.cmdL, flags: Modifiers.cgShift, time: 0.15)])
        XCTAssertEqual(a, [])
    }

    func testCapsLockDoesNotBreakIt() {
        var m = matcher()
        let caps = KeyEventDesc(kind: .flagsChanged, keyCode: KeyCodes.capsLock, flags: 0x10000, time: 0.08)
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.05), caps, K.cmdDown(0.12), K.cmdUp(0.17)]), [.text])
    }

    func testTripleTapFiresOnce() {
        var m = matcher()
        let a = run(&m, [K.cmdDown(0), K.cmdUp(0.04), K.cmdDown(0.08), K.cmdUp(0.12), K.cmdDown(0.16), K.cmdUp(0.2)])
        XCTAssertEqual(a, [.text])
    }

    func testTwoDoubleTaps() {
        var m = matcher()
        let a = run(&m, [K.cmdDown(0), K.cmdUp(0.04), K.cmdDown(0.08), K.cmdUp(0.12),
                         K.cmdDown(2), K.cmdUp(2.04), K.cmdDown(2.08), K.cmdUp(2.12)])
        XCTAssertEqual(a, [.text, .text])
    }

    func testIgnoredWhileOwnTextFieldIsKey() {
        var m = matcher()
        m.textFieldIsKey = true
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.05), K.cmdDown(0.1), K.cmdUp(0.15)]), [])
    }

    func testWindowFromConfig() {
        var cfg = HotkeyConfig.defaults
        cfg.windowMs = 600
        var m = matcher(cfg)
        XCTAssertEqual(run(&m, [K.cmdDown(0), K.cmdUp(0.2), K.cmdDown(0.5), K.cmdUp(0.7)]), [.text])
    }

    func testVoiceKeyWithFnFlag() {
        var m = matcher()
        XCTAssertEqual(m.handle(K.key("f4", K.cmdFlag | K.lDev | K.fnFlag, 1)), [.voice])
    }

    func testVoiceKeyRepeatIgnored() {
        var m = matcher()
        XCTAssertEqual(m.handle(K.key("f4", K.cmdFlag | K.fnFlag, 1, repeat: true)), [])
    }

    func testVoiceKeyNeedsExactModifiers() {
        var m = matcher()
        XCTAssertEqual(m.handle(K.key("f4", K.fnFlag, 1)), [])
        XCTAssertEqual(m.handle(K.key("f4", K.cmdFlag | Modifiers.cgShift, 1)), [])
    }

    func testCmdF4DoesNotStartADoubleTap() {
        var m = matcher()
        // ⌘ down, F4, ⌘ up, then one more ⌘ tap: only the voice action.
        let a = run(&m, [K.cmdDown(0), K.key("f4", K.cmdFlag | K.lDev | K.fnFlag, 0.05), K.cmdUp(0.1),
                         K.cmdDown(0.15), K.cmdUp(0.2)])
        XCTAssertEqual(a, [.voice])
    }

    func testStopKeyAndEscape() {
        var m = matcher()
        let ctrlOpt = Modifiers.cgControl | Modifiers.cgAlternate
        XCTAssertEqual(m.handle(K.key("escape", ctrlOpt, 1)), [.stop])
        XCTAssertEqual(m.handle(K.key("escape", 0, 2)), [.escape])
        XCTAssertEqual(m.handle(K.key("escape", Modifiers.cgShift, 3)), [.escape])
        XCTAssertEqual(m.handle(K.key("escape", K.cmdFlag, 4)), [])  // ⌘Esc is someone else's
    }

    func testFallbackVoiceKey() {
        var cfg = HotkeyConfig.defaults
        cfg.voice = HotkeyConfig.fallbackVoice
        var m = matcher(cfg)
        XCTAssertEqual(m.handle(K.key("space", Modifiers.cgControl | Modifiers.cgAlternate, 1)), [.voice])
        XCTAssertEqual(m.handle(K.key("space", Modifiers.cgControl, 2)), [])
    }

    func testTextComboConfig() {
        var cfg = HotkeyConfig.defaults
        cfg.text = .combo(KeyCombo.parse("ctrl+opt+t")!)
        var m = matcher(cfg)
        XCTAssertEqual(m.handle(K.key("t", Modifiers.cgControl | Modifiers.cgAlternate, 1)), [.text])
        XCTAssertEqual(run(&m, [K.cmdDown(2), K.cmdUp(2.05), K.cmdDown(2.1), K.cmdUp(2.15)]), [])
    }
}
