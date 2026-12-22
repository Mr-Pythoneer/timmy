import Foundation

/// The seven dot states (contract §4).
public enum DotState: String, CaseIterable {
    case idle, listening, thinking, acting, speaking, needsYou = "needs_you", error

    /// Priority when several apply: needs you > speaking > listening > acting > thinking > error > idle.
    public var priority: Int {
        switch self {
        case .needsYou: return 6
        case .speaking: return 5
        case .listening: return 4
        case .acting: return 3
        case .thinking: return 2
        case .error: return 1
        case .idle: return 0
        }
    }

    public static func named(_ s: String) -> DotState? {
        let n = s.lowercased().replacingOccurrences(of: "-", with: "_").replacingOccurrences(of: " ", with: "_")
        if n == "needsyou" || n == "needs" { return .needsYou }
        return DotState(rawValue: n)
    }

    public var label: String {
        switch self {
        case .idle: return "Idle"
        case .listening: return "Listening"
        case .thinking: return "Thinking"
        case .acting: return "Acting"
        case .speaking: return "Speaking"
        case .needsYou: return "Needs you"
        case .error: return "Error"
        }
    }
}

/// Maps what the app does and what the core reports to a dot state. Pure: time
/// is passed in, so tests replay recorded event sequences without waiting.
public struct AgentStateMachine {
    public static let errorSeconds = 2.5
    /// A request from another client (CLI) has no reply on our connection; it
    /// counts as running until `final`, or this long after its last event.
    public static let foreignQuietSeconds = 15.0

    public private(set) var micOpen = false
    /// Our own `handle` ids still waiting for their reply.
    public private(set) var ownRequests: Set<Int> = []
    public private(set) var toolRunning = false
    public private(set) var speaking = false
    public private(set) var openConfirms: Set<String> = []
    public private(set) var openTakeovers: Set<String> = []
    public private(set) var needsUser = false
    public private(set) var errorUntil: Double? = nil
    public private(set) var foreignUntil: Double? = nil
    /// Our connection serial (from ping), so foreign requests can be told apart.
    public var myConn: Int? = nil

    public init() {}

    static let thinkingEvents: Set<String> = ["route", "plan", "thinking", "chat_token", "answer_token", "tool_result",
                                              "decision", "escalation", "budget", "injection_flag"]

    // MARK: inputs

    public mutating func micOpened() { micOpen = true }
    public mutating func micClosed() { micOpen = false }

    public mutating func handleSent(id: Int) {
        ownRequests.insert(id)
        errorUntil = nil
    }

    public mutating func reply(id: Int?, ok: Bool, errorCode: String?, now: Double) {
        guard let id, ownRequests.contains(id) else { return }
        ownRequests.remove(id)
        if ownRequests.isEmpty {
            toolRunning = false
            needsUser = false
        }
        if !ok && errorCode != "stopped" {
            errorUntil = now + AgentStateMachine.errorSeconds
        }
    }

    /// The core could not be started or reached.
    public mutating func spawnFailed(now: Double) {
        errorUntil = now + AgentStateMachine.errorSeconds
    }

    /// The connection dropped (core exited or we disconnected): nothing on the core side is live any more.
    public mutating func disconnected(now: Double) {
        let wasWorking = !ownRequests.isEmpty
        ownRequests.removeAll()
        toolRunning = false
        speaking = false
        openConfirms.removeAll()
        openTakeovers.removeAll()
        needsUser = false
        foreignUntil = nil
        if wasWorking { errorUntil = now + AgentStateMachine.errorSeconds }
    }

    public mutating func event(_ name: String, data: JSONDict, req: Int?, origin: Int?, now: Double) {
        let foreign = origin != nil && myConn != nil && origin != myConn
        if foreign && (AgentStateMachine.thinkingEvents.contains(name) || name == "tool_call") {
            foreignUntil = now + AgentStateMachine.foreignQuietSeconds
        }
        switch name {
        case "tool_call":
            toolRunning = true
        case "tool_result":
            toolRunning = false
        case "speech_start":
            speaking = true
        case "speech_end":
            speaking = false
        case "confirm":
            if let id = data["confirm_id"] as? String { openConfirms.insert(id) }
        case "confirm_closed":
            if let id = data["confirm_id"] as? String { openConfirms.remove(id) }
        case "takeover_request":
            if let id = data["takeover_id"] as? String { openTakeovers.insert(id) } else { needsUser = true }
        case "takeover_closed":
            if let id = data["takeover_id"] as? String { openTakeovers.remove(id) }
            needsUser = false
        case "needs_user":
            needsUser = true
        case "error":
            errorUntil = now + AgentStateMachine.errorSeconds
        case "final":
            toolRunning = false
            needsUser = false
            if foreign { foreignUntil = nil }
        case "shutdown":
            disconnected(now: now)
        default:
            break
        }
    }

    // MARK: output

    public var running: Bool { !ownRequests.isEmpty }

    public func foreignRunning(now: Double) -> Bool { (foreignUntil ?? 0) > now }

    public var needsYou: Bool { !openConfirms.isEmpty || !openTakeovers.isEmpty || needsUser }

    public var working: Bool { !ownRequests.isEmpty }

    /// Nothing on the core side is waiting or playing (used for the 30 s idle disconnect).
    public func coreIdle(now: Double) -> Bool {
        ownRequests.isEmpty && !speaking && !needsYou && !foreignRunning(now: now)
    }

    public func state(now: Double) -> DotState {
        var candidates: [DotState] = [.idle]
        if needsYou { candidates.append(.needsYou) }
        if speaking { candidates.append(.speaking) }
        if micOpen { candidates.append(.listening) }
        let working = running || foreignRunning(now: now)
        if working && toolRunning { candidates.append(.acting) }
        if working { candidates.append(.thinking) }
        if let e = errorUntil, e > now { candidates.append(.error) }
        return candidates.max(by: { $0.priority < $1.priority })!
    }

    /// When the state may change on its own (error fading, a foreign request going quiet).
    public func nextDeadline(now: Double) -> Double? {
        [errorUntil, foreignUntil].compactMap { $0 }.filter { $0 > now }.min()
    }
}

/// What the voice key does in each state (contract §5).
public enum VoiceKeyAction: Equatable {
    case startListening, finishListening, stopSpeech, ignore
}

public enum VoiceKeyPolicy {
    public static func action(for state: DotState) -> VoiceKeyAction {
        switch state {
        case .idle, .error: return .startListening
        case .listening: return .finishListening
        case .speaking: return .stopSpeech
        case .thinking, .acting, .needsYou: return .ignore
        }
    }
}
