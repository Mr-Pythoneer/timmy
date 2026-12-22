/// When Timmy shuts down (the core, its models and its browser; the dot in the menu bar stays, it hears the hotkeys).
/// Esc, a click on the answer or closing the panel ends it at once. An answer that fades by itself leaves half a minute
/// for a follow-up question, because loading the models again takes seconds.
public struct ClosePolicy: Equatable {
    public var barShown = false, listening = false, speaking = false, cardShown = false
    public var panelOpen = false, running = false, needsYou = false, foreign = false
    /// You are working in Timmy's browser (a login, a CAPTCHA). Esc belongs to that page.
    public var takeover = false

    public init() {}

    /// Esc closes Timmy when something of it is on screen or audible, whichever app has the keyboard.
    public var escapeCloses: Bool { !takeover && (barShown || listening || speaking || cardShown) }

    /// Nothing left to show, do or answer, so nothing should keep running.
    public var nothingLeft: Bool {
        !barShown && !listening && !speaking && !cardShown && !panelOpen && !running && !needsYou && !takeover && !foreign
    }
}
