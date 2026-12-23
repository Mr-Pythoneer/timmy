import Foundation

// Wire pieces of the core IPC protocol v1 (docs/ipc.md) that need no socket:
// line framing, request encoding and message classification.

public typealias JSONDict = [String: Any]

/// Splits a byte stream into `\n`-terminated lines.
public struct LineSplitter {
    public static let maxLine = 16 * 1024 * 1024
    var buffer = Data()

    public init() {}

    public enum Failure: Error { case lineTooLong }

    /// Append bytes; returns the complete lines (without the newline). Empty lines are skipped.
    public mutating func append(_ data: Data) throws -> [Data] {
        buffer.append(data)
        var lines: [Data] = []
        while let nl = buffer.firstIndex(of: 0x0A) {
            let line = buffer[buffer.startIndex..<nl]
            buffer.removeSubrange(buffer.startIndex...nl)
            if !line.isEmpty { lines.append(Data(line)) }
        }
        if buffer.count > LineSplitter.maxLine { buffer.removeAll(); throw Failure.lineTooLong }
        return lines
    }
}

public enum CoreMessage {
    /// Has `id` and `ok`, no `event`.
    case reply(id: Int?, ok: Bool, result: JSONDict, errorCode: String?, errorMessage: String?)
    /// Has `event`.
    case event(name: String, data: JSONDict, req: Int?, origin: Int?)
    case invalid(String)

    /// Classify one line. Unknown fields are ignored (protocol rule: additive changes keep v1).
    public static func parse(_ line: Data) -> CoreMessage {
        guard let any = try? JSONSerialization.jsonObject(with: line), let obj = any as? JSONDict else {
            return .invalid("not a JSON object")
        }
        if let v = obj["v"] as? Int, v != 1 { return .invalid("unsupported protocol version \(v)") }
        if let name = obj["event"] as? String {
            let data = obj["data"] as? JSONDict ?? [:]
            return .event(name: name, data: data, req: intValue(obj["req"]), origin: intValue(obj["origin"]))
        }
        if let ok = obj["ok"] as? Bool {
            let err = obj["error"] as? JSONDict
            return .reply(id: intValue(obj["id"]), ok: ok, result: obj["result"] as? JSONDict ?? [:],
                          errorCode: err?["code"] as? String, errorMessage: err?["message"] as? String)
        }
        return .invalid("neither a reply nor an event")
    }

    static func intValue(_ any: Any?) -> Int? {
        if let i = any as? Int { return i }
        if let n = any as? NSNumber { return n.intValue }
        if let s = any as? String { return Int(s) }
        return nil
    }

    /// `{"v":1,"id":N,"method":…,"params":{…}}\n`
    public static func request(id: Int, method: String, params: JSONDict?) -> Data {
        var obj: JSONDict = ["v": 1, "id": id, "method": method]
        if let params { obj["params"] = params }
        var data = (try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])) ?? Data()
        data.append(0x0A)
        return data
    }
}

/// One-line summaries of core events for the activity panel and the bar's status line.
public enum EventText {
    public static func clip(_ s: String, _ n: Int) -> String {
        let flat = s.replacingOccurrences(of: "\n", with: " ")
        return flat.count <= n ? flat : String(flat.prefix(n - 1)) + "…"
    }

    static func compactArgs(_ any: Any?) -> String {
        guard let d = any as? JSONDict, !d.isEmpty else { return "" }
        let parts = d.keys.sorted().map { k -> String in
            let v = d[k]
            let s: String
            if let str = v as? String { s = str } else if let v { s = "\(v)" } else { s = "null" }
            return "\(k)=\(clip(s, 40))"
        }
        return parts.joined(separator: " ")
    }

    /// Log line for the activity panel, or nil for events that are not worth a line (tokens).
    public static func logLine(event name: String, data d: JSONDict) -> String? {
        switch name {
        case "route":
            let cats = (d["categories"] as? [String])?.joined(separator: ",") ?? ""
            return "route: \(d["route"] as? String ?? "?")" + (cats.isEmpty ? "" : " (\(cats))")
        case "plan": return "plan: " + clip(d["text"] as? String ?? "", 160)
        case "thinking": return "thinking: " + clip(d["text"] as? String ?? "", 160)
        case "tool_call": return "→ \(d["tool"] as? String ?? "?") \(compactArgs(d["args"]))"
        case "tool_result":
            let ok = (d["ok"] as? Bool) ?? false
            return (ok ? "✓ " : "✗ ") + clip(d["output"] as? String ?? "", 160)
        case "decision":
            return "policy: \(d["action"] as? String ?? "?") tier \(d["tier"] ?? "?") \(d["rule"] as? String ?? "")"
        case "confirm":
            if d["confirm_id"] != nil { return "asks: " + clip(d["plain"] as? String ?? "", 160) }
            return "confirm → " + (((d["approved"] as? Bool) ?? false) ? "allowed" : "denied")
        case "confirm_closed":
            return "confirm closed: \(((d["allow"] as? Bool) ?? false) ? "allowed" : "denied") (\(d["by"] as? String ?? "?"))"
        case "needs_user": return "needs you: " + clip(d["reason"] as? String ?? "", 160)
        case "takeover_request": return "takeover: " + clip(d["reason"] as? String ?? "", 160)
        case "takeover_closed": return "takeover closed (\(d["by"] as? String ?? "?"))"
        case "injection_flag": return "⚠︎ untrusted instructions flagged in \(d["source"] as? String ?? "content")"
        case "budget": return "budget: \(d["which"] as? String ?? "") \(d["detail"] as? String ?? "")"
        case "error": return "error: \(d["where"] as? String ?? "") \(clip(d["error"] as? String ?? "", 160))"
        case "escalation": return "escalation"
        case "final":
            return "final: " + clip(d["summary"] as? String ?? "", 160)
        case "speech_start": return "speaking"
        case "speech_end": return ((d["stopped"] as? Bool) ?? false) ? "speech stopped" : "speech done"
        case "chat_token", "answer_token", "answer_reset", "speech_sentence": return nil
        case "shutdown": return "core shutting down"
        default: return nil
        }
    }

    /// What a tool call is doing, in plain words ("Opening Notes…"). Nothing from a page or a file is quoted.
    static func doing(_ tool: String, _ args: JSONDict) -> String {
        func arg(_ k: String, _ n: Int = 40) -> String? {
            (args[k] as? String).map { clip($0.trimmingCharacters(in: .whitespacesAndNewlines), n) }.flatMap { $0.isEmpty ? nil : $0 }
        }
        func host(_ k: String) -> String? { arg(k, 400).flatMap { URL(string: $0)?.host }.map { $0.replacingOccurrences(of: "www.", with: "") } }
        switch tool {
        case "": return "Working…"
        case "web_search": return arg("query").map { "Searching for “\($0)”…" } ?? "Searching…"
        case "fs_search": return "Looking for files…"
        case "fs_list": return "Looking in a folder…"
        case "fs_read": return "Reading a file…"
        case "fs_write": return "Writing a file…"
        case "fs_move": return "Moving files…"
        case "fs_copy": return "Copying files…"
        case "fs_trash": return "Moving files to the Trash…"
        case "read_notes", "write_note": return tool == "read_notes" ? "Checking my notes…" : "Making a note…"
        case "open_app": return "Opening \(arg("name") ?? arg("app") ?? "the app")…"
        case "open_url", "browser_open": return host("url").map { "Opening \($0)…" } ?? "Opening the page…"
        case "browser_read", "browser_snapshot", "browser_wait_for", "browser_scroll": return "Reading the page…"
        case "browser_click", "browser_type", "browser_press", "browser_back", "browser_tabs": return "Using the browser…"
        case "browser_download": return "Downloading…"
        case "screenshot", "browser_screenshot", "look", "ocr", "ui_tree": return "Looking at the screen…"
        case "ui_act", "input_click", "input_type", "input_key", "input_scroll", "window_manage": return "Using the app…"
        case "calendar_events": return "Checking your calendar…"
        case "system_info": return "Checking your Mac…"
        case "disk_scan": return "Measuring the disk…"
        case "run_shell": return "Running a command…"
        case "applescript", "shortcuts_run": return "Running an automation…"
        case "clipboard_read", "clipboard_write": return "Using the clipboard…"
        case "set_timer", "list_timers", "cancel_timer": return "Checking timers…"
        case "calc": return "Doing the maths…"
        case "activate_skill", "find_tools": return "Finding the right tool…"
        case "final_answer": return "Writing the answer…"
        case let t where t.hasPrefix("mcp__app-"):      // an app bridge: "mcp__app-google-chrome__tabs"
            let app = t.dropFirst("mcp__app-".count).components(separatedBy: "__")[0]
            return "Using \(app.split(separator: "-").map { $0.prefix(1).uppercased() + $0.dropFirst() }.joined(separator: " "))…"
        default: return "Using \(tool.replacingOccurrences(of: "_", with: " "))…"
        }
    }

    /// Short status for the top bar while working.
    public static func status(event name: String, data d: JSONDict) -> String? {
        switch name {
        case "route":
            return (d["route"] as? String) == "chat" ? "Thinking…" : "Working on it…"
        case "plan": return "Planning…"
        case "tool_call":
            return doing(d["tool"] as? String ?? "", d["args"] as? JSONDict ?? [:])
        case "needs_user", "takeover_request": return "Needs you"
        case "confirm": return d["confirm_id"] != nil ? "Waiting for your OK" : nil
        default: return nil
        }
    }
}
