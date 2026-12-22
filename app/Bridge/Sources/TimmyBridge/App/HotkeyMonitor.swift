import AppKit
import CoreGraphics
import TimmyLogic

/// Listen-only CGEventTap on keyDown/keyUp/flagsChanged (contract §5). It never
/// swallows or changes an event; the pure `HotkeyMatcher` decides what a key means.
/// Needs Input Monitoring. Keys are never logged, only the actions they trigger.
final class HotkeyMonitor {
    var onAction: ((HotkeyAction) -> Void)?
    private(set) var matcher: HotkeyMatcher
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?
    private var retryTimer: Timer?

    var isRunning: Bool { tap != nil }
    var config: HotkeyConfig { matcher.config }

    init(config: HotkeyConfig) {
        matcher = HotkeyMatcher(config: config)
    }

    var textFieldIsKey: Bool {
        get { matcher.textFieldIsKey }
        set { matcher.textFieldIsKey = newValue }
    }

    func update(config: HotkeyConfig) {
        matcher = HotkeyMatcher(config: config)
    }

    /// Start the tap; without Input Monitoring, check again every 15 s until it is granted
    /// (the preflight call is cheap and never prompts).
    func start() {
        guard tap == nil else { return }
        if !CGPreflightListenEventAccess() {
            alog("hotkeys: Input Monitoring not granted; will retry when it is")
            scheduleRetry()
            return
        }
        let mask = (1 << CGEventType.keyDown.rawValue) | (1 << CGEventType.keyUp.rawValue)
            | (1 << CGEventType.flagsChanged.rawValue)
        guard let tap = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap,
                                          options: .listenOnly, eventsOfInterest: CGEventMask(mask),
                                          callback: hotkeyTapCallback,
                                          userInfo: Unmanaged.passUnretained(self).toOpaque()) else {
            alog("hotkeys: could not create the event tap; will retry")
            scheduleRetry()
            return
        }
        self.tap = tap
        let src = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
        source = src
        CFRunLoopAddSource(CFRunLoopGetMain(), src, .commonModes)
        CGEvent.tapEnable(tap: tap, enable: true)
        retryTimer?.invalidate()
        retryTimer = nil
        let c = matcher.config
        let text: String
        switch c.text {
        case .doubleTapCmd: text = "double_tap_cmd(\(c.windowMs)ms)"
        case .combo(let k): text = k.description
        }
        alog("hotkeys: listening (listen-only tap) voice=\(c.voice) text=\(text) stop=\(c.stop)")
    }

    private func scheduleRetry() {
        guard retryTimer == nil else { return }
        retryTimer = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in
            guard let self, CGPreflightListenEventAccess() else { return }
            self.retryTimer?.invalidate()
            self.retryTimer = nil
            self.start()
        }
        retryTimer?.tolerance = 5
    }

    func stop() {
        if let tap { CGEvent.tapEnable(tap: tap, enable: false) }
        if let source { CFRunLoopRemoveSource(CFRunLoopGetMain(), source, .commonModes) }
        tap = nil
        source = nil
    }

    fileprivate func handle(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let tap { CGEvent.tapEnable(tap: tap, enable: true) }
            alog("hotkeys: tap was disabled (\(type == .tapDisabledByTimeout ? "timeout" : "user input")); re-enabled")
            return
        }
        let kind: KeyEventDesc.Kind
        switch type {
        case .keyDown: kind = .keyDown
        case .keyUp: kind = .keyUp
        case .flagsChanged: kind = .flagsChanged
        default: return
        }
        // Keys Timmy presses in other apps (input_key, or a script through System Events) never work its own hotkeys:
        // an Esc it sends to close a dialog must not close Timmy.
        let sender = pid_t(truncatingIfNeeded: event.getIntegerValueField(.eventSourceUnixProcessID))
        if sender == getpid() { return }
        if kind == .keyDown, sender != 0, event.getIntegerValueField(.keyboardEventKeycode) == Int64(KeyCodes.escape),
           NSRunningApplication(processIdentifier: sender)?.bundleIdentifier == "com.apple.systemevents" { return }
        let desc = KeyEventDesc(
            kind: kind,
            keyCode: UInt16(truncatingIfNeeded: event.getIntegerValueField(.keyboardEventKeycode)),
            flags: event.flags.rawValue,
            isRepeat: event.getIntegerValueField(.keyboardEventAutorepeat) != 0,
            time: uptime())
        for action in matcher.handle(desc) { onAction?(action) }
    }
}

private func hotkeyTapCallback(proxy: CGEventTapProxy, type: CGEventType, event: CGEvent,
                               refcon: UnsafeMutableRawPointer?) -> Unmanaged<CGEvent>? {
    if let refcon {
        Unmanaged<HotkeyMonitor>.fromOpaque(refcon).takeUnretainedValue().handle(type: type, event: event)
    }
    return Unmanaged.passUnretained(event)
}
