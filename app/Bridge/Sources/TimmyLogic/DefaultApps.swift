import Foundation

/// The user's default apps, saved in ~/.timmy/defaults.json. Only this app writes the file; the core reads it for every
/// request (core/src/timmy_core/defaults.py holds the same rules and has the last word).
public struct DefaultApps: Equatable {
    /// A job another app can do. `key` is the file's key, `own` the Mac's own app.
    public struct Job: Equatable {
        public let key, title, own: String
        /// Apps offered if they are installed; "Other app…" covers the rest.
        public let others: [String]
    }

    public static let jobs: [Job] = [
        Job(key: "notes", title: "Notes", own: "Notes",
            others: ["com.electron.trilium-notes", "com.microsoft.onenote.mac", "md.obsidian", "notion.id", "net.shinyfrog.bear"]),
        Job(key: "email", title: "Email", own: "Mail",
            others: ["com.microsoft.Outlook", "org.mozilla.thunderbird", "com.readdle.SparkDesktop"]),
        Job(key: "todo", title: "To-do list", own: "Reminders",
            others: ["com.todoist.mac.Todoist", "com.microsoft.to-do-mac", "com.culturedcode.ThingsMac"]),
        Job(key: "messages", title: "Messages", own: "Messages",
            others: ["com.hnc.Discord", "com.tinyspeck.slackmacgap", "net.whatsapp.WhatsApp", "com.tencent.xinWeChat",
                     "ru.keepcoder.Telegram", "com.microsoft.teams2"]),
        Job(key: "music", title: "Music", own: "Music", others: ["com.spotify.client", "org.videolan.vlc"]),
    ]
    public static let claudePlaces: [(key: String, title: String)] = [("chat", "Chat"), ("code", "Code"), ("cowork", "Cowork")]
    public static let maxNames = 50

    public struct Name: Equatable {
        public var name, target: String
        public init(name: String, target: String) { self.name = name; self.target = target }
    }

    public var ledger = false
    public var claude = "chat"
    public var links = ""                       // "" = the Mac's default browser
    public var apps: [String: String] = [:]     // job key -> app, only where it isn't the Mac's own
    public var names: [Name] = []

    public init() {}

    public init(json: Data?) {
        guard let json, let o = try? JSONSerialization.jsonObject(with: json) as? [String: Any] else { return }
        ledger = o["calendar"] as? String == "ledger"
        if let c = o["claude"] as? String, Self.claudePlaces.contains(where: { $0.key == c }) { claude = c }
        links = o["links"] as? String ?? ""
        for j in Self.jobs {
            if let a = o[j.key] as? String, !a.isEmpty, a.caseInsensitiveCompare(j.own) != .orderedSame { apps[j.key] = a }
        }
        names = (o["names"] as? [String: String] ?? [:]).map { Name(name: $0.key, target: $0.value) }.sorted { $0.name < $1.name }
    }

    public var json: Data {
        var o: [String: Any] = ["calendar": ledger ? "ledger" : "apple", "claude": claude]
        if !links.isEmpty { o["links"] = links }
        for (k, v) in apps { o[k] = v }
        var saved: [String: String] = [:]
        for n in names.prefix(Self.maxNames) where Self.problem(n, isApp: { _ in true }) == nil {
            saved[Self.clean(n.name).lowercased()] = Self.target(n.target)
        }
        if !saved.isEmpty { o["names"] = saved }
        return (try? JSONSerialization.data(withJSONObject: o, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])) ?? Data("{}".utf8)
    }

    // MARK: Names

    static let badSchemes: Set<String> = ["file", "javascript", "data", "vbscript", "about", "blob", "x-apple.systempreferences"]

    static func clean(_ s: String) -> String { s.split(whereSeparator: \.isWhitespace).joined(separator: " ") }

    static func scheme(_ s: String) -> String? {
        s.range(of: #"^[A-Za-z][A-Za-z0-9+.-]*:"#, options: .regularExpression).map { s[$0].dropLast().lowercased() }
    }

    /// What gets saved: "example.com/x" is a web address, "Steam.app" is Steam.
    public static func target(_ raw: String) -> String {
        let s = clean(raw)
        if scheme(s) != nil { return s }
        if s.hasSuffix(".app") { return String(s.dropLast(4)) }
        if s.range(of: #"^[\w-]+(\.[\w-]+)*\.[A-Za-z]{2,}(/\S*)?$"#, options: .regularExpression) != nil { return "https://" + s }
        return s
    }

    /// Why this name can't be used, for the user. nil = fine.
    public static func problem(_ n: Name, isApp: (String) -> Bool) -> String? {
        let name = clean(n.name), t = target(n.target)
        if name.count < 2 { return "Give it a name of at least 2 letters." }
        if name.count > 40 { return "That name is too long." }
        if t.isEmpty { return "Which app or link does it mean?" }
        if let s = scheme(t) {
            if badSchemes.contains(s) { return "Timmy doesn't open \(s): links from a name." }
            if t.count > 500 || t.contains(" ") || t.count == s.count + 1 { return "That isn't a complete link." }
            if ["http", "https"].contains(s), (URLComponents(string: t)?.host ?? "").isEmpty { return "That isn't a complete link." }
            return nil
        }
        return isApp(t) ? nil : "There is no app called “\(t)”. A link starts with https://."
    }
}
