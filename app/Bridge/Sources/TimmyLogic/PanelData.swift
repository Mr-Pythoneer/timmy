import Foundation

// Pure pieces of the panel (Phase 7 contract §3) that need no AppKit:
// the chat history file, and text for the Log tab (audit records, models/memory).

// MARK: chat history

/// One turn of the Chat tab. Text only; audio is never stored.
public struct ChatTurn: Codable, Equatable {
    public enum Role: String, Codable { case you, timmy }
    public var role: Role
    public var text: String
    /// "text" or "voice" for your turns; nil for Timmy's.
    public var modality: String?
    /// Unix time, seconds.
    public var ts: Double
    /// Timmy's turn is an error message, not an answer.
    public var error: Bool?

    public init(role: Role, text: String, modality: String? = nil, ts: Double, error: Bool? = nil) {
        self.role = role
        self.text = text
        self.modality = modality
        self.ts = ts
        self.error = error
    }
}

/// `~/.timmy/state/chat.jsonl`: one JSON turn per line, the last `limit` turns,
/// file mode 0600 (directory 0700). Bad lines are skipped, never fatal.
public final class ChatStore {
    public static let defaultLimit = 500
    /// Longer texts are cut (the history is for reading back, not an archive).
    public static let maxText = 20_000

    public let path: String
    public let limit: Int
    public private(set) var turns: [ChatTurn] = []
    /// Lines currently in the file (can exceed `limit` until the next append trims it).
    private var linesInFile = 0

    public init(path: String, limit: Int = ChatStore.defaultLimit) {
        self.path = path
        self.limit = max(1, limit)
        load()
    }

    public func load() {
        turns = []
        linesInFile = 0
        guard let data = FileManager.default.contents(atPath: path) else { return }
        let dec = JSONDecoder()
        for line in data.split(separator: 0x0A, omittingEmptySubsequences: true) {
            linesInFile += 1
            if let t = try? dec.decode(ChatTurn.self, from: Data(line)) { turns.append(t) }
        }
        if turns.count > limit { turns.removeFirst(turns.count - limit) }
    }

    /// Append one turn; rewrites the file with the last `limit` turns when it would grow past that.
    public func append(_ turn: ChatTurn) throws {
        var t = turn
        if t.text.count > ChatStore.maxText { t.text = String(t.text.prefix(ChatStore.maxText)) + "…" }
        turns.append(t)
        if turns.count > limit { turns.removeFirst(turns.count - limit) }
        try ensureDir()
        if linesInFile + 1 > limit {
            try rewrite()
        } else {
            var line = try ChatStore.encode(t)
            line.append(0x0A)
            let fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
            guard fd >= 0 else { throw ChatStoreError.io("open \(path): errno \(errno)") }
            defer { close(fd) }
            fchmod(fd, 0o600)
            let ok = line.withUnsafeBytes { buf -> Bool in
                var off = 0
                while off < buf.count {
                    let n = write(fd, buf.baseAddress! + off, buf.count - off)
                    if n > 0 { off += n } else if n < 0 && errno == EINTR { continue } else { return false }
                }
                return true
            }
            guard ok else { throw ChatStoreError.io("write \(path): errno \(errno)") }
            linesInFile += 1
        }
    }

    /// Forget everything (Chat tab › Clear).
    public func clear() throws {
        turns = []
        try ensureDir()
        try rewrite()
    }

    private func rewrite() throws {
        var data = Data()
        for t in turns {
            data.append(try ChatStore.encode(t))
            data.append(0x0A)
        }
        let tmp = path + ".tmp"
        unlink(tmp)
        guard FileManager.default.createFile(atPath: tmp, contents: data, attributes: [.posixPermissions: 0o600]) else {
            throw ChatStoreError.io("create \(tmp)")
        }
        chmod(tmp, 0o600)
        guard rename(tmp, path) == 0 else { throw ChatStoreError.io("rename to \(path): errno \(errno)") }
        linesInFile = turns.count
    }

    private func ensureDir() throws {
        let dir = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        chmod(dir, 0o700)
    }

    static func encode(_ t: ChatTurn) throws -> Data {
        let e = JSONEncoder()
        e.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try e.encode(t)
    }
}

public enum ChatStoreError: Error, CustomStringConvertible {
    case io(String)
    public var description: String { switch self { case .io(let s): return s } }
}

// MARK: Log tab text

public enum AuditFormat {
    /// The audit's own kinds (core/src/timmy_core/safety/audit.py) plus `route`, which the session also writes.
    public static let kinds = ["request", "route", "plan", "proposal", "decision", "confirm", "result", "final",
                               "error", "injection_flag"]

    static let hidden: Set<String> = ["hash", "prev", "seq", "ts", "kind", "session"]
    /// Fields worth showing first, in this order.
    static let preferred = ["summary", "plain", "tool", "action", "tier", "rule", "reason", "ok", "output", "allow", "by",
                            "route", "source", "text", "error"]

    /// "HH:MM:SS" from the record's ISO time (`2026-12-21T11:15:06.871-05:00`), or "".
    public static func time(_ rec: JSONDict) -> String {
        guard let ts = rec["ts"] as? String, ts.count >= 19 else { return "" }
        let start = ts.index(ts.startIndex, offsetBy: 11)
        return String(ts[start..<ts.index(start, offsetBy: 8)])
    }

    public static func kind(_ rec: JSONDict) -> String { rec["kind"] as? String ?? "?" }

    /// One line: preferred fields first, then the rest, `key=value`, values clipped.
    public static func summary(_ rec: JSONDict, max: Int = 400) -> String {
        var parts: [String] = []
        var seen = Set<String>()
        func add(_ k: String) {
            guard !hidden.contains(k), !seen.contains(k), let v = rec[k], !(v is NSNull) else { return }
            seen.insert(k)
            let s = value(v)
            if s.isEmpty { return }
            parts.append(k == "summary" || k == "plain" ? EventText.clip(s, 160) : "\(k)=\(EventText.clip(s, 80))")
        }
        for k in preferred { add(k) }
        for k in rec.keys.sorted() { add(k) }
        return EventText.clip(parts.joined(separator: "  "), max)
    }

    /// Every field, one per line, for the expanded view and Copy.
    public static func full(_ rec: JSONDict) -> String {
        rec.keys.sorted().filter { $0 != "hash" && $0 != "prev" }.map { "\($0): \(value(rec[$0] as Any))" }.joined(separator: "\n")
    }

    static func value(_ v: Any) -> String {
        switch v {
        case let s as String: return s
        case let n as NSNumber:
            if CFGetTypeID(n) == CFBooleanGetTypeID() { return n.boolValue ? "true" : "false" }
            return n.stringValue
        case is NSNull: return "null"
        default:
            if JSONSerialization.isValidJSONObject(v), let d = try? JSONSerialization.data(withJSONObject: v, options: [.sortedKeys]) {
                return String(decoding: d, as: UTF8.self)
            }
            return "\(v)"
        }
    }

    /// `audit_tail` gives newest last; the tab shows newest first.
    public static func newestFirst(_ entries: [JSONDict]) -> [JSONDict] { entries.reversed() }
}

public enum StatusFormat {
    /// Models and memory from a `status` result: `session.models` (ModelManager.status()) and `memory`.
    public static func modelsAndMemory(_ status: JSONDict) -> String {
        var lines: [String] = []
        let models = ((status["session"] as? JSONDict)?["models"] as? JSONDict) ?? (status["models"] as? JSONDict)
        if let m = models {
            if let err = m["error"] as? String {
                lines.append("Models: unavailable (\(EventText.clip(err, 120)))")
            } else {
                var head: [String] = []
                if let used = num(m["used"]), let budget = num(m["budget"]) { head.append(gb(used) + " of " + gb(budget) + " model budget used") }
                if let avail = num(m["macos_available"]) { head.append(gb(avail) + " available to macOS") }
                if !head.isEmpty { lines.append(head.joined(separator: " · ")) }
                let loaded = (m["models"] as? JSONDict) ?? [:]
                if loaded.isEmpty {
                    lines.append("No models loaded.")
                } else {
                    for name in loaded.keys.sorted() {
                        let e = loaded[name] as? JSONDict ?? [:]
                        var bits: [String] = []
                        if let roles = e["roles"] as? [String], !roles.isEmpty { bits.append(roles.joined(separator: ", ")) }
                        if let f = num(e["process_footprint"]) ?? num(e["budgeted"]) { bits.append(gb(f)) }
                        if let idle = num(e["idle_s"]) {
                            var t = "idle \(Int(idle)) s"
                            if let lim = num(e["unload_after_s"]) { t += " of \(Int(lim)) s" }
                            bits.append(t)
                        }
                        if let busy = num(e["busy"]), busy > 0 { bits.append("busy") }
                        lines.append("• \(name)" + (bits.isEmpty ? "" : ": " + bits.joined(separator: " · ")))
                    }
                }
            }
        }
        if let mem = status["memory"] as? JSONDict {
            var bits: [String] = []
            if let rss = num(mem["core_rss_gb"]) { bits.append("core " + gb(rss)) }
            if let a = num(mem["macos_available_gb"]) { bits.append(gb(a) + " free for macOS") }
            if !bits.isEmpty { lines.append("Memory: " + bits.joined(separator: " · ")) }
        }
        if let up = num(status["uptime_s"]) { lines.append("Core up \(Timeline.duration(up)), \(Int(num(status["clients"]) ?? 0)) client(s)") }
        return lines.isEmpty ? "No model information from the core." : lines.joined(separator: "\n")
    }

    static func num(_ any: Any?) -> Double? { (any as? NSNumber)?.doubleValue }

    static func gb(_ v: Double) -> String { String(format: v < 10 ? "%.2f GB" : "%.1f GB", v) }
}

/// What a `handle` reply's `route` says. It is an object (`jsonable(Route)`:
/// `{"route": "tool"|"chat", "categories": [...], ...}`); older cores sent a string.
public enum ReplyRoute {
    public static func name(_ any: Any?) -> String {
        if let s = any as? String { return s }
        if let d = any as? JSONDict, let r = d["route"] as? String { return r }
        return "?"
    }
}
