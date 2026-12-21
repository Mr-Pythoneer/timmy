import Foundation

// The panel's Thinking tab (Phase 7 contract §3): a live timeline of one run,
// built from decoded core events. Pure: time is passed in, so tests replay
// recorded event sequences.

public struct TimelineEntry: Equatable {
    public enum Kind: String, Equatable {
        case request, route, plan, thinking, tool, confirm, injection, needsUser, takeover, browser,
             reply, final, error, budget, escalation, skill, note
    }

    public let id: Int
    public var kind: Kind
    /// One line: what happened.
    public var title: String
    /// Second line (result summary, answer…); empty when there is none.
    public var summary: String
    /// Full text shown when expanded (args, output, reasons).
    public var detail: String
    /// Policy tier from the `decision` (tools) or the ask (confirmations).
    public var tier: Int?
    /// nil = not finished or not applicable.
    public var ok: Bool?
    /// Amber: injection flags, budget hits, steps after untrusted content.
    public var warning: Bool
    /// When it happened (the caller's clock, seconds).
    public var at: Double
    public var duration: Double?
    public var collapsed: Bool

    /// Pairing keys: the loop's tool call id, the server's confirm/takeover id.
    public internal(set) var key: String?
    /// A tool call without its result yet, an unanswered question.
    public internal(set) var pending: Bool
}

public struct Timeline {
    public private(set) var entries: [TimelineEntry] = []
    /// The request text ("" for a run started by another client before we saw it).
    public private(set) var request = ""
    public private(set) var modality = ""
    public private(set) var startedAt: Double?
    public private(set) var finishedAt: Double?
    /// Which `handle` this run belongs to: (origin connection, request id).
    public private(set) var req: Int?
    public private(set) var origin: Int?
    /// Started by our own `begin` (false: a run of another client, seen only through events).
    public private(set) var ours = false

    private var nextID = 1
    private var replyEntry: Int?

    public init() {}

    public var isEmpty: Bool { entries.isEmpty }
    public var running: Bool { startedAt != nil && finishedAt == nil }
    /// When the last entry was added (for a run of another client, which may never send `final`).
    public var lastActivity: Double? { entries.last?.at }

    public func elapsed(now: Double) -> Double? {
        guard let s = startedAt else { return nil }
        return (finishedAt ?? now) - s
    }

    // MARK: input

    /// Our own request: clears the previous run.
    public mutating func begin(request text: String, modality: String, req: Int?, origin: Int?, now: Double) {
        self = Timeline()
        request = text
        self.modality = modality
        self.req = req
        self.origin = origin
        ours = true
        startedAt = now
        add(.request, title: (modality == "voice" ? "You said: " : "You asked: ") + EventText.clip(text, 200),
            detail: text, at: now)
    }

    /// Our request was re-sent under a new id (an older core rejected `muted`): same run.
    public mutating func rebind(req: Int) { self.req = req }

    /// Events the timeline doesn't show (high-rate or UI-only).
    public static let ignored: Set<String> = ["browser_frame", "page", "speech_start", "speech_end", "shutdown",
                                       "takeover"]

    /// Feed one decoded core event. Events of a different request start a new run.
    public mutating func feed(_ name: String, data d: JSONDict, req: Int?, origin: Int?, now: Double) {
        if Timeline.ignored.contains(name) { return }
        if let req, !belongs(req: req, origin: origin) {
            self = Timeline()
            self.req = req
            self.origin = origin
            startedAt = now
            add(.request, title: "Request from another client", detail: "", at: now)
        } else if req == nil && startedAt == nil {
            return   // browser lifecycle with no run to attach to
        }
        if let req, self.req == req, self.origin == nil { self.origin = origin }

        switch name {
        case "route":
            let route = d["route"] as? String ?? "?"
            let cats = (d["categories"] as? [String]) ?? []
            var detail: [String] = []
            if let r = d["reason"] as? String, !r.isEmpty { detail.append("reason: " + r) }
            var meta: [String] = []
            if let s = d["source"] as? String { meta.append("source " + s) }
            if let c = (d["confidence"] as? NSNumber)?.doubleValue { meta.append(String(format: "confidence %.2f", c)) }
            if let ms = (d["ms"] as? NSNumber)?.doubleValue { meta.append(String(format: "%.1f ms", ms)) }
            if (d["needs_browser"] as? Bool) == true { meta.append("needs the browser") }
            if (d["needs_vision"] as? Bool) == true { meta.append("needs vision") }
            if !meta.isEmpty { detail.append(meta.joined(separator: " · ")) }
            add(.route, title: "Route: \(route)" + (cats.isEmpty ? "" : " (\(cats.joined(separator: ", ")))"),
                summary: EventText.clip(d["reason"] as? String ?? "", 160), detail: detail.joined(separator: "\n"), at: now)
        case "plan":
            let t = d["text"] as? String ?? ""
            add(.plan, title: "Plan", summary: EventText.clip(t, 200), detail: t, at: now)
        case "thinking":
            let t = d["text"] as? String ?? ""
            add(.thinking, title: "Thinking", summary: EventText.clip(t, 200), detail: t, at: now)
        case "tool_call":
            let tool = d["tool"] as? String ?? "?"
            let args = EventText.compactArgs(d["args"])
            var detail = "tool: \(tool)"
            if let p = d["plain"] as? String, !p.isEmpty { detail += "\n" + p }
            detail += "\nargs: " + Timeline.pretty(d["args"])
            let i = add(.tool, title: args.isEmpty ? tool : "\(tool)  \(EventText.clip(args, 120))", detail: detail, at: now)
            entries[i].key = Timeline.idString(d["id"])
            entries[i].pending = true
        case "decision":
            let line = "policy: \(d["action"] as? String ?? "?")"
                + ((d["rule"] as? String).map { $0.isEmpty ? "" : " (\($0))" } ?? "")
                + ((d["reason"] as? String).map { $0.isEmpty ? "" : ": \($0)" } ?? "")
            if let i = toolEntry(for: d["id"]) {
                entries[i].tier = (d["tier"] as? NSNumber)?.intValue
                entries[i].detail += "\n" + line
            }
        case "tool_result":
            let ok = (d["ok"] as? Bool) ?? false
            let out = Timeline.text(d["output"])
            if let i = toolEntry(for: d["id"]) {
                entries[i].ok = ok
                entries[i].pending = false
                entries[i].duration = max(0, now - entries[i].at)
                entries[i].summary = EventText.clip(out, 200)
                entries[i].detail += "\n\nresult (\(ok ? "ok" : "failed")):\n" + out
            } else {
                let i = add(.tool, title: "Result", summary: EventText.clip(out, 200), detail: out, at: now)
                entries[i].ok = ok
            }
        case "confirm":
            if let cid = d["confirm_id"] as? String {
                let plain = d["plain"] as? String ?? "Allow this step?"
                var detail = plain
                if let tool = d["tool"] as? String { detail += "\ntool: \(tool) " + EventText.compactArgs(d["args"]) }
                if let r = d["reason"] as? String, !r.isEmpty { detail += "\nwhy: " + r }
                let src = d["source"] as? String ?? ""
                if !src.isEmpty { detail += "\nfollows untrusted content from " + src }
                let i = add(.confirm, title: "Asked you: " + EventText.clip(plain, 160), summary: "Waiting for your answer",
                            detail: detail, at: now)
                entries[i].tier = (d["tier"] as? NSNumber)?.intValue
                entries[i].warning = !src.isEmpty
                entries[i].key = "confirm:" + cid
                entries[i].pending = true
            } else if let approved = d["approved"] as? Bool {
                // The loop's after-the-fact note. When the ask is in this run, confirm_closed already said it.
                if entries.contains(where: { $0.kind == .confirm && $0.key != nil }) { break }
                let i = add(.confirm, title: "Confirmation: " + (approved ? "allowed" : "denied"),
                            detail: d["plain"] as? String ?? "", at: now)
                entries[i].ok = approved
            }
        case "confirm_closed":
            guard let cid = d["confirm_id"] as? String,
                  let i = entries.lastIndex(where: { $0.key == "confirm:" + cid }) else { break }
            let allow = (d["allow"] as? Bool) ?? false
            let by = d["by"] as? String ?? "answered"
            entries[i].ok = allow
            entries[i].pending = false
            entries[i].duration = max(0, now - entries[i].at)
            entries[i].summary = (allow ? "Allowed" : "Denied") + (by == "answered" ? "" : " (\(by))")
        case "injection_flag":
            let src = d["source"] as? String ?? "content"
            let matches = (d["matches"] as? [Any])?.map { "\($0)" } ?? []
            let i = add(.injection, title: "Untrusted instructions flagged in \(EventText.clip(src, 80))",
                        summary: EventText.clip(matches.joined(separator: " · "), 160),
                        detail: (["source: " + src] + matches.map { "• " + $0 }).joined(separator: "\n"), at: now)
            entries[i].warning = true
        case "needs_user":
            let reason = d["reason"] as? String ?? "This page needs you."
            add(.needsUser, title: "Needs you: " + EventText.clip(reason, 160), summary: d["url"] as? String ?? "",
                detail: Timeline.pretty(d), at: now)
        case "takeover_request":
            let i = add(.takeover, title: "Takeover requested: " + EventText.clip(d["reason"] as? String ?? "", 140),
                        summary: d["url"] as? String ?? "", detail: Timeline.pretty(d), at: now)
            entries[i].key = "takeover:" + (d["takeover_id"] as? String ?? "")
            entries[i].pending = true
        case "takeover_closed":
            let key = "takeover:" + (d["takeover_id"] as? String ?? "")
            let by = d["by"] as? String ?? ""
            let back = (d["handed_back"] as? Bool) ?? false
            if let i = entries.lastIndex(where: { $0.key == key }) {
                entries[i].ok = back
                entries[i].pending = false
                entries[i].duration = max(0, now - entries[i].at)
                entries[i].summary = back ? "Handed back" : "Not handed back (\(by))"
            }
        case "takeover_start":
            let by = d["by"] as? String ?? "agent"
            add(.takeover, title: by == "user" ? "You took over the browser" : "You have the browser",
                summary: [d["reason"] as? String ?? "", d["url"] as? String ?? ""].filter { !$0.isEmpty }.joined(separator: " · "),
                detail: Timeline.pretty(d), at: now)
        case "takeover_end":
            add(.takeover, title: "Browser handed back to Timmy", summary: d["url"] as? String ?? "", detail: "", at: now)
        case "browser_launched":
            let headless = (d["headless"] as? Bool) ?? false
            add(.browser, title: "Browser started" + (headless ? " (hidden)" : ""), detail: "", at: now)
        case "browser_closed":
            add(.browser, title: "Browser closed", detail: "", at: now)
        case "dialog":
            add(.browser, title: "Page dialog (\(d["type"] as? String ?? "?"))",
                summary: EventText.clip(d["message"] as? String ?? "", 160), detail: d["message"] as? String ?? "", at: now)
        case "chat_token":
            let t = d["text"] as? String ?? ""
            if let i = replyEntry.flatMap(index(of:)) {
                entries[i].detail += t
                entries[i].summary = EventText.clip(entries[i].detail, 300)
            } else {
                let i = add(.reply, title: "Answer", summary: EventText.clip(t, 300), detail: t, at: now)
                replyEntry = entries[i].id
            }
        case "final":
            let verified = (d["verified"] as? [Any])?.map { "\($0)" } ?? []
            let notVerified = (d["not_verified"] as? [Any])?.map { "\($0)" } ?? []
            let stopped = d["stopped"] as? String
            var detail: [String] = []
            if !verified.isEmpty { detail.append("verified:\n" + verified.map { "• " + $0 }.joined(separator: "\n")) }
            if !notVerified.isEmpty { detail.append("not verified:\n" + notVerified.map { "• " + $0 }.joined(separator: "\n")) }
            if let s = (d["steps"] as? NSNumber)?.intValue { detail.append("steps: \(s)") }
            if let s = stopped { detail.append("stopped: " + s) }
            if let n = d["needs_user"] as? String, !n.isEmpty { detail.append("needs you: " + n) }
            let verdict = stopped != nil ? "stopped" : (notVerified.isEmpty ? "verified" : "not verified")
            let i = add(.final, title: "Final (\(verdict))", summary: EventText.clip(d["summary"] as? String ?? "", 300),
                        detail: ((d["summary"] as? String ?? "") + "\n\n" + detail.joined(separator: "\n")).trimmingCharacters(in: .whitespacesAndNewlines),
                        at: now)
            entries[i].ok = stopped == nil && notVerified.isEmpty
            if !ours { finishedAt = now }
        case "error":
            let i = add(.error, title: "Error" + ((d["where"] as? String).map { " in \($0)" } ?? ""),
                        summary: EventText.clip(Timeline.text(d["error"]), 200), detail: Timeline.pretty(d), at: now)
            entries[i].ok = false
        case "budget":
            let i = add(.budget, title: "Budget: \(d["which"] as? String ?? "")",
                        summary: EventText.clip(Timeline.text(d["detail"]), 160), detail: Timeline.pretty(d), at: now)
            entries[i].warning = true
        case "escalation":
            add(.escalation, title: "Escalation", summary: EventText.clip(Timeline.text(d["reason"] ?? d["why"]), 160),
                detail: Timeline.pretty(d), at: now)
        case "skill_activated", "skill_preopened":
            let n = (d["name"] ?? d["skill"]).map { "\($0)" } ?? "?"
            add(.skill, title: (name == "skill_activated" ? "Skill: " : "Skill ready: ") + n, detail: Timeline.pretty(d), at: now)
        default:
            break   // unknown kinds are ignored (protocol rule)
        }
    }

    /// The `handle` reply arrived: the run is over.
    public mutating func finish(answer: String?, error: String?, now: Double) {
        guard startedAt != nil, finishedAt == nil else { return }
        if let error {
            let i = add(.error, title: "Failed", summary: EventText.clip(error, 200), detail: error, at: now)
            entries[i].ok = false
        } else if let answer, !answer.isEmpty {
            let finalSummary = entries.last(where: { $0.kind == .final })?.summary
            if let i = replyEntry.flatMap(index(of:)) {
                entries[i].detail = answer
                entries[i].summary = EventText.clip(answer, 300)
            } else if finalSummary != EventText.clip(answer, 300) {   // the final already says it
                add(.reply, title: "Answer", summary: EventText.clip(answer, 300), detail: answer, at: now)
            }
        }
        for i in entries.indices where entries[i].pending && entries[i].kind == .tool { entries[i].pending = false }
        finishedAt = now
    }

    public mutating func toggle(_ id: Int) {
        if let i = index(of: id) { entries[i].collapsed.toggle() }
    }

    public mutating func setCollapsed(_ id: Int, _ collapsed: Bool) {
        if let i = index(of: id) { entries[i].collapsed = collapsed }
    }

    // MARK: output

    /// Entries whose title, summary or detail contain `query` (case- and diacritic-insensitive). Empty query: all.
    public func filtered(_ query: String) -> [TimelineEntry] {
        let q = query.trimmingCharacters(in: .whitespaces)
        if q.isEmpty { return entries }
        return entries.filter { e in
            [e.title, e.summary, e.detail].contains { $0.range(of: q, options: [.caseInsensitive, .diacriticInsensitive]) != nil }
        }
    }

    /// One entry as text: offset from the run start, status, title, badges, then the detail indented.
    public func text(of e: TimelineEntry, full: Bool = true) -> String {
        var head = "[" + Timeline.offset(e.at - (startedAt ?? e.at)) + "] "
        head += e.ok.map { $0 ? "✓ " : "✗ " } ?? (e.warning ? "⚠︎ " : "")
        head += e.title
        var badges: [String] = []
        if let t = e.tier { badges.append("tier \(t)") }
        if let d = e.duration { badges.append(Timeline.duration(d)) }
        if !badges.isEmpty { head += "  (" + badges.joined(separator: ", ") + ")" }
        var lines = [head]
        let body = full ? e.detail : e.summary
        if !body.isEmpty {
            lines += body.components(separatedBy: "\n").map { "    " + $0 }
        } else if full && !e.summary.isEmpty {
            lines.append("    " + e.summary)
        }
        return lines.joined(separator: "\n")
    }

    /// The whole run as text, for Copy.
    public func asText(entries subset: [TimelineEntry]? = nil) -> String {
        var out: [String] = []
        if !request.isEmpty { out.append("Request (\(modality.isEmpty ? "text" : modality)): \(request)") }
        if let s = startedAt {
            let el = (finishedAt ?? entries.last?.at ?? s) - s
            out.append((finishedAt == nil ? "Running, " : "Finished, ") + Timeline.duration(el))
        }
        out.append("")
        for e in subset ?? entries { out.append(text(of: e)) }
        return out.joined(separator: "\n")
    }

    // MARK: helpers

    @discardableResult
    private mutating func add(_ kind: TimelineEntry.Kind, title: String, summary: String = "", detail: String, at: Double) -> Int {
        entries.append(TimelineEntry(id: nextID, kind: kind, title: title, summary: summary, detail: detail, tier: nil, ok: nil,
                                     warning: false, at: at, duration: nil, collapsed: true, key: nil, pending: false))
        nextID += 1
        return entries.count - 1
    }

    private func index(of id: Int) -> Int? { entries.firstIndex(where: { $0.id == id }) }

    private func belongs(req: Int, origin: Int?) -> Bool {
        guard startedAt != nil, self.req == req else { return false }
        return self.origin == nil || origin == nil || self.origin == origin
    }

    /// The tool entry a `decision`/`tool_result` belongs to: by `id` when present, else the oldest open one.
    private func toolEntry(for id: Any?) -> Int? {
        if let key = Timeline.idString(id), let i = entries.lastIndex(where: { $0.kind == .tool && $0.key == key }) {
            return i
        }
        return entries.firstIndex(where: { $0.kind == .tool && $0.pending })
    }

    static func idString(_ any: Any?) -> String? {
        switch any {
        case let s as String: return s.isEmpty ? nil : s
        case let n as NSNumber: return n.stringValue
        default: return nil
        }
    }

    static func text(_ any: Any?) -> String {
        switch any {
        case nil: return ""
        case let s as String: return s
        default: return pretty(any)
        }
    }

    static func pretty(_ any: Any?) -> String {
        guard let any else { return "" }
        if let s = any as? String { return s }
        if JSONSerialization.isValidJSONObject(any),
           let d = try? JSONSerialization.data(withJSONObject: any, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]) {
            return String(decoding: d, as: UTF8.self)
        }
        return "\(any)"
    }

    public static func offset(_ s: Double) -> String { String(format: "+%.1f s", max(0, s)) }

    public static func duration(_ s: Double) -> String {
        if s < 1 { return String(format: "%.0f ms", s * 1000) }
        if s < 60 { return String(format: "%.1f s", s) }
        return String(format: "%d min %02d s", Int(s) / 60, Int(s) % 60)
    }
}
