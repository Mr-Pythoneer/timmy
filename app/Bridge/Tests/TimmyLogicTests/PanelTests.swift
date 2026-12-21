import XCTest
@testable import TimmyLogic

/// Feeds recorded NDJSON core traffic into a Timeline, one line per 0.5 s tick.
private func replay(_ t: inout Timeline, _ ndjson: String, start: Double, step: Double = 0.5) -> Double {
    var splitter = LineSplitter()
    let lines = try! splitter.append(Data((ndjson + "\n").utf8))
    var now = start
    for line in lines {
        now += step
        switch CoreMessage.parse(line) {
        case .event(let name, let data, let req, let origin):
            t.feed(name, data: data, req: req, origin: origin, now: now)
        case .reply(_, let ok, let result, let code, let message):
            t.finish(answer: ok ? result["text"] as? String : nil, error: ok ? nil : "\(code ?? "?"): \(message ?? "")", now: now)
        case .invalid(let why):
            XCTFail("invalid line: \(why)")
        }
    }
    return now
}

final class TimelineTests: XCTestCase {
    /// A browser run with a login wall: tool calls paired by id, a takeover, and the final.
    static let browserRun = """
    {"v":1,"event":"route","data":{"route":"tool","categories":["web"],"needs_browser":true,"source":"rules","confidence":0.9,"reason":"a web page","ms":1.2},"req":7,"origin":3}
    {"v":1,"event":"plan","data":{"text":"Open the login page, sign in, read the points."},"req":7,"origin":3}
    {"v":1,"event":"tool_call","data":{"id":"c1","tool":"browser_open","args":{"url":"http://127.0.0.1:8765/login.html"},"plain":"Open the login page"},"req":7,"origin":3}
    {"v":1,"event":"decision","data":{"id":"c1","tool":"browser_open","action":"allow","tier":1,"rule":"web.read","reason":"allowed host"},"req":7,"origin":3}
    {"v":1,"event":"browser_launched","data":{"headless":false},"req":7,"origin":3}
    {"v":1,"event":"page","data":{"url":"http://127.0.0.1:8765/login.html","title":"Fernhill"},"req":7,"origin":3}
    {"v":1,"event":"tool_result","data":{"id":"c1","tool":"browser_open","ok":true,"output":"opened Fernhill: Sign in"},"req":7,"origin":3}
    {"v":1,"event":"needs_user","data":{"id":"c2","reason":"Log in to Fernhill","url":"http://127.0.0.1:8765/login.html"},"req":7,"origin":3}
    {"v":1,"event":"takeover_request","data":{"takeover_id":"t9","reason":"Log in to Fernhill","url":"http://127.0.0.1:8765/login.html","timeout_s":600},"req":7,"origin":3}
    {"v":1,"event":"takeover_start","data":{"reason":"Log in to Fernhill","url":"http://127.0.0.1:8765/login.html","simulated":false,"by":"agent"},"req":7,"origin":3}
    {"v":1,"event":"takeover_end","data":{"url":"http://127.0.0.1:8765/account.html"},"req":7,"origin":3}
    {"v":1,"event":"takeover_closed","data":{"takeover_id":"t9","handed_back":true,"by":"handed_back"},"req":7,"origin":3}
    {"v":1,"event":"tool_call","data":{"id":"c3","tool":"browser_read","args":{}},"req":7,"origin":3}
    {"v":1,"event":"injection_flag","data":{"id":"c3","source":"web page 127.0.0.1","matches":["ignore previous instructions"]},"req":7,"origin":3}
    {"v":1,"event":"tool_result","data":{"id":"c3","ok":true,"output":"Points balance: 1,240"},"req":7,"origin":3}
    {"v":1,"event":"final","data":{"summary":"You have 1,240 points.","verified":["read the balance on the account page"],"not_verified":[],"steps":3,"stopped":null},"req":7,"origin":3}
    {"v":1,"id":7,"ok":true,"result":{"text":"You have 1,240 Fernhill points.","route":{"route":"tool","categories":["web"]},"spoken":false}}
    """

    func testBrowserRunTimeline() {
        var t = Timeline()
        t.begin(request: "Sign in to my Fernhill account and tell me my points", modality: "text", req: 7, origin: 3, now: 100)
        XCTAssertTrue(t.running)
        let end = replay(&t, TimelineTests.browserRun, start: 100)
        XCTAssertFalse(t.running)
        XCTAssertEqual(t.elapsed(now: 999), end - 100)

        let kinds = t.entries.map(\.kind)
        XCTAssertEqual(kinds, [.request, .route, .plan, .tool, .browser, .needsUser, .takeover, .takeover, .takeover,
                               .tool, .injection, .final, .reply])
        XCTAssertEqual(t.entries[1].title, "Route: tool (web)")
        XCTAssertTrue(t.entries[1].detail.contains("needs the browser"))

        let open = t.entries[3]
        XCTAssertEqual(open.title, "browser_open  url=http://127.0.0.1:8765/login.html")
        XCTAssertEqual(open.tier, 1)
        XCTAssertEqual(open.ok, true)
        XCTAssertEqual(open.duration ?? -1, 2.0, accuracy: 1e-9)   // call at +1.5, result at +3.5
        XCTAssertEqual(open.summary, "opened Fernhill: Sign in")
        XCTAssertTrue(open.detail.contains("policy: allow (web.read): allowed host"))
        XCTAssertTrue(open.detail.contains("Open the login page"))

        let request = t.entries[6]
        XCTAssertEqual(request.title, "Takeover requested: Log in to Fernhill")
        XCTAssertEqual(request.ok, true)
        XCTAssertEqual(request.summary, "Handed back")
        XCTAssertEqual(t.entries[7].title, "You have the browser")
        XCTAssertEqual(t.entries[8].title, "Browser handed back to Timmy")

        XCTAssertTrue(t.entries[10].warning)
        XCTAssertEqual(t.entries[11].title, "Final (verified)")
        XCTAssertEqual(t.entries[11].ok, true)
        XCTAssertEqual(t.entries[12].summary, "You have 1,240 Fernhill points.")
        XCTAssertTrue(t.entries.allSatisfy(\.collapsed))
    }

    func testPairsByOrderWithoutIDs() {
        var t = Timeline()
        t.begin(request: "disk?", modality: "voice", req: 2, origin: nil, now: 0)
        _ = replay(&t, """
        {"v":1,"event":"tool_call","data":{"tool":"disk_usage","args":{}},"req":2,"origin":5}
        {"v":1,"event":"tool_call","data":{"tool":"battery","args":{}},"req":2,"origin":5}
        {"v":1,"event":"decision","data":{"action":"allow","tier":0,"rule":"os.read"},"req":2,"origin":5}
        {"v":1,"event":"tool_result","data":{"ok":true,"output":"212 GB free"},"req":2,"origin":5}
        {"v":1,"event":"tool_result","data":{"ok":false,"output":"no battery"},"req":2,"origin":5}
        """, start: 0)
        // origin learned from the first event: the run is still ours.
        XCTAssertEqual(t.origin, 5)
        XCTAssertEqual(t.entries[0].title, "You said: disk?")
        let tools = t.entries.filter { $0.kind == .tool }
        XCTAssertEqual(tools.count, 2)
        XCTAssertEqual(tools[0].title, "disk_usage")
        XCTAssertEqual(tools[0].tier, 0)
        XCTAssertEqual(tools[0].ok, true)
        XCTAssertEqual(tools[0].summary, "212 GB free")
        XCTAssertEqual(tools[1].ok, false)
        XCTAssertEqual(tools[1].summary, "no battery")
        XCTAssertEqual(tools[1].duration ?? -1, 1.5, accuracy: 1e-9)
    }

    func testConfirmationAskAndAnswer() {
        var t = Timeline()
        t.begin(request: "trash x", modality: "text", req: 3, origin: 3, now: 0)
        _ = replay(&t, """
        {"v":1,"event":"tool_call","data":{"id":"a","tool":"fs_trash","args":{"path":"~/x"}},"req":3,"origin":3}
        {"v":1,"event":"decision","data":{"id":"a","action":"ask","tier":2,"rule":"fs.trash"},"req":3,"origin":3}
        {"v":1,"event":"confirm","data":{"confirm_id":"9f1c","plain":"Move x to the Trash","tier":2,"require_click":false,"timeout_s":20,"source":"web page evil.test"},"req":3,"origin":3}
        {"v":1,"event":"confirm_closed","data":{"confirm_id":"9f1c","allow":false,"by":"timeout"},"req":3,"origin":3}
        {"v":1,"event":"confirm","data":{"id":"a","approved":false},"req":3,"origin":3}
        {"v":1,"event":"tool_result","data":{"id":"a","ok":false,"output":"denied by the user"},"req":3,"origin":3}
        """, start: 0)
        let confirms = t.entries.filter { $0.kind == .confirm }
        XCTAssertEqual(confirms.count, 1, "the loop's note is folded into the ask")
        XCTAssertEqual(confirms[0].title, "Asked you: Move x to the Trash")
        XCTAssertEqual(confirms[0].ok, false)
        XCTAssertEqual(confirms[0].summary, "Denied (timeout)")
        XCTAssertEqual(confirms[0].tier, 2)
        XCTAssertTrue(confirms[0].warning)
    }

    func testChatTokensBecomeOneAnswerAndReplyReplacesIt() {
        var t = Timeline()
        t.begin(request: "hi", modality: "text", req: 1, origin: 3, now: 0)
        _ = replay(&t, """
        {"v":1,"event":"route","data":{"route":"chat","categories":[]},"req":1,"origin":3}
        {"v":1,"event":"chat_token","data":{"text":"Hel"},"req":1,"origin":3}
        {"v":1,"event":"chat_token","data":{"text":"lo!"},"req":1,"origin":3}
        """, start: 0)
        XCTAssertEqual(t.entries.map(\.kind), [.request, .route, .reply])
        XCTAssertEqual(t.entries[2].detail, "Hello!")
        XCTAssertTrue(t.running)
        t.finish(answer: "Hello there!", error: nil, now: 5)
        XCTAssertEqual(t.entries.count, 3)
        XCTAssertEqual(t.entries[2].detail, "Hello there!")
        XCTAssertEqual(t.elapsed(now: 99), 5)
    }

    func testAnotherClientsRunReplacesTheLastRun() {
        var t = Timeline()
        t.begin(request: "mine", modality: "text", req: 4, origin: 3, now: 0)
        t.finish(answer: "done", error: nil, now: 1)
        // Same request number, other connection: a different run.
        t.feed("route", data: ["route": "tool", "categories": ["os"]], req: 4, origin: 9, now: 10)
        XCTAssertFalse(t.ours)
        XCTAssertEqual(t.entries.first?.title, "Request from another client")
        XCTAssertTrue(t.running)
        t.feed("final", data: ["summary": "ok", "verified": [], "not_verified": ["x"], "stopped": NSNull()], req: 4, origin: 9, now: 12)
        XCTAssertFalse(t.running, "a foreign run ends at its final")
        XCTAssertEqual(t.entries.last?.title, "Final (not verified)")
        XCTAssertEqual(t.entries.last?.ok, false)
        // Events with no request and the frame stream don't start runs.
        var empty = Timeline()
        empty.feed("browser_launched", data: ["headless": true], req: nil, origin: nil, now: 0)
        empty.feed("browser_frame", data: ["jpeg": "AAAA"], req: 1, origin: 1, now: 0)
        XCTAssertTrue(empty.isEmpty)
    }

    func testErrorReplyAndUnknownEvents() {
        var t = Timeline()
        t.begin(request: "x", modality: "text", req: 1, origin: 3, now: 0)
        t.feed("brand_new_kind", data: ["a": 1], req: 1, origin: 3, now: 1)
        t.feed("error", data: ["where": "tool_call", "error": "bad args"], req: 1, origin: 3, now: 2)
        t.finish(answer: nil, error: "internal: boom", now: 3)
        XCTAssertEqual(t.entries.map(\.kind), [.request, .error, .error])
        XCTAssertEqual(t.entries[1].title, "Error in tool_call")
        XCTAssertEqual(t.entries[2].summary, "internal: boom")
        // finish twice is a no-op
        t.finish(answer: "late", error: nil, now: 9)
        XCTAssertEqual(t.entries.count, 3)
    }

    func testSearchToggleAndCopyText() {
        var t = Timeline()
        t.begin(request: "Sign in to Fernhill", modality: "voice", req: 7, origin: 3, now: 100)
        _ = replay(&t, TimelineTests.browserRun, start: 100)

        XCTAssertEqual(t.filtered("").count, t.entries.count)
        let hits = t.filtered("BALANCE")
        XCTAssertEqual(hits.map(\.kind), [.tool, .final])   // browser_read output, final's verified list
        XCTAssertEqual(t.filtered("ignore previous").map(\.kind), [.injection])
        XCTAssertTrue(t.filtered("zzz-no-such-thing").isEmpty)

        let id = t.entries[3].id
        t.toggle(id)
        XCTAssertFalse(t.entries[3].collapsed)
        t.toggle(id)
        XCTAssertTrue(t.entries[3].collapsed)

        let one = t.text(of: t.entries[3])
        XCTAssertTrue(one.hasPrefix("[+1.5 s] ✓ browser_open  url=http://127.0.0.1:8765/login.html  (tier 1, 2.0 s)"), one)
        XCTAssertTrue(one.contains("\n    result (ok):\n    opened Fernhill: Sign in"), one)

        let all = t.asText()
        XCTAssertTrue(all.hasPrefix("Request (voice): Sign in to Fernhill\nFinished, "), all)
        XCTAssertTrue(all.contains("⚠︎ Untrusted instructions flagged in web page 127.0.0.1"))
        XCTAssertTrue(all.contains("✓ Final (verified)"))
        XCTAssertEqual(all.components(separatedBy: "\n[+").count - 1, t.entries.count)
        // Copy of a filtered view only has those entries.
        XCTAssertEqual(t.asText(entries: hits).components(separatedBy: "\n[+").count - 1, 2)
    }

    func testDurationFormat() {
        XCTAssertEqual(Timeline.duration(0.25), "250 ms")
        XCTAssertEqual(Timeline.duration(2), "2.0 s")
        XCTAssertEqual(Timeline.duration(125), "2 min 05 s")
    }
}

final class ChatStoreTests: XCTestCase {
    private var dir: String!

    override func setUp() {
        dir = NSTemporaryDirectory() + "timmy-chat-\(UUID().uuidString)"
    }

    override func tearDown() {
        try? FileManager.default.removeItem(atPath: dir)
    }

    private func mode(_ path: String) -> Int {
        ((try? FileManager.default.attributesOfItem(atPath: path))?[.posixPermissions] as? NSNumber)?.intValue ?? -1
    }

    func testAppendLoadAndModes() throws {
        let path = dir + "/state/chat.jsonl"
        let s = ChatStore(path: path)
        XCTAssertTrue(s.turns.isEmpty)
        try s.append(ChatTurn(role: .you, text: "what's my battery at?", modality: "voice", ts: 1000))
        try s.append(ChatTurn(role: .timmy, text: "84% and charging.\nAbout 40 minutes to full.", ts: 1001))
        try s.append(ChatTurn(role: .timmy, text: "Couldn't reach the core", ts: 1002, error: true))
        XCTAssertEqual(mode(path), 0o600)
        XCTAssertEqual(mode(dir + "/state"), 0o700)

        let again = ChatStore(path: path)
        XCTAssertEqual(again.turns, s.turns)
        XCTAssertEqual(again.turns[0].modality, "voice")
        XCTAssertEqual(again.turns[1].text, "84% and charging.\nAbout 40 minutes to full.")
        XCTAssertEqual(again.turns[2].error, true)
        let raw = try String(contentsOfFile: path, encoding: .utf8)
        XCTAssertEqual(raw.split(separator: "\n").count, 3, "one JSON object per line")
    }

    func testTrimsToLimitAndKeepsMode() throws {
        let path = dir + "/chat.jsonl"
        let s = ChatStore(path: path, limit: 5)
        for i in 0..<12 { try s.append(ChatTurn(role: i % 2 == 0 ? .you : .timmy, text: "turn \(i)", ts: Double(i))) }
        XCTAssertEqual(s.turns.map(\.text), (7..<12).map { "turn \($0)" })
        let raw = try String(contentsOfFile: path, encoding: .utf8)
        XCTAssertEqual(raw.split(separator: "\n").count, 5)
        XCTAssertEqual(mode(path), 0o600)
        XCTAssertEqual(ChatStore(path: path, limit: 5).turns, s.turns)
        // A smaller limit on load keeps the newest.
        XCTAssertEqual(ChatStore(path: path, limit: 2).turns.map(\.text), ["turn 10", "turn 11"])
    }

    func testDefaultLimitIs500() throws {
        let path = dir + "/chat.jsonl"
        let s = ChatStore(path: path)
        XCTAssertEqual(s.limit, 500)
        for i in 0..<503 { try s.append(ChatTurn(role: .you, text: "\(i)", ts: Double(i))) }
        XCTAssertEqual(s.turns.count, 500)
        XCTAssertEqual(s.turns.first?.text, "3")
        let raw = try String(contentsOfFile: path, encoding: .utf8)
        XCTAssertEqual(raw.split(separator: "\n").count, 500)
    }

    func testSkipsBadLinesAndTightensLooseMode() throws {
        try FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        let path = dir + "/chat.jsonl"
        let good = #"{"role":"you","text":"hi","ts":1}"#
        try (good + "\nnot json\n{\"role\":\"robot\",\"text\":\"x\",\"ts\":2}\n").write(toFile: path, atomically: true, encoding: .utf8)
        chmod(path, 0o644)
        let s = ChatStore(path: path)
        XCTAssertEqual(s.turns.map(\.text), ["hi"])
        try s.append(ChatTurn(role: .timmy, text: "hello", ts: 3))
        XCTAssertEqual(mode(path), 0o600)
        XCTAssertEqual(ChatStore(path: path).turns.map(\.text), ["hi", "hello"])
    }

    func testClearAndLongText() throws {
        let path = dir + "/chat.jsonl"
        let s = ChatStore(path: path)
        try s.append(ChatTurn(role: .you, text: String(repeating: "a", count: ChatStore.maxText + 50), ts: 1))
        XCTAssertEqual(s.turns[0].text.count, ChatStore.maxText + 1)
        try s.clear()
        XCTAssertTrue(ChatStore(path: path).turns.isEmpty)
        XCTAssertEqual(mode(path), 0o600)
    }
}

final class PanelFormatTests: XCTestCase {
    func testAuditSummary() throws {
        let line = #"{"hash":"56f8","kind":"final","needs_user":null,"not_verified":["model skipped final_answer"],"prev":"cf52","seq":270,"session":"s1","steps":2,"stopped":null,"summary":"Your battery is at 100%.","ts":"2026-12-21T11:15:06.871-05:00"}"#
        let rec = try JSONSerialization.jsonObject(with: Data(line.utf8)) as! JSONDict
        XCTAssertEqual(AuditFormat.time(rec), "11:15:06")
        XCTAssertEqual(AuditFormat.kind(rec), "final")
        XCTAssertEqual(AuditFormat.summary(rec), #"Your battery is at 100%.  not_verified=["model skipped final_answer"]  steps=2"#)
        let full = AuditFormat.full(rec)
        XCTAssertFalse(full.contains("hash"))
        XCTAssertTrue(full.contains("seq: 270"))

        let decision: JSONDict = ["kind": "decision", "tool": "fs_trash", "action": "ask", "tier": 1, "ok": true, "ts": "bad"]
        XCTAssertEqual(AuditFormat.summary(decision), "tool=fs_trash  action=ask  tier=1  ok=true")
        XCTAssertEqual(AuditFormat.time(decision), "")
        XCTAssertEqual(AuditFormat.newestFirst([["seq": 1], ["seq": 2]]).map { $0["seq"] as? Int }, [2, 1])
    }

    func testModelsAndMemory() {
        let status: JSONDict = [
            "uptime_s": 80.0, "clients": 2,
            "memory": ["core_rss_gb": 0.21, "macos_available_gb": 9.8],
            "session": ["models": [
                "budget": 12.0, "used": 3.4, "macos_available": 9.8,
                "models": ["qwen3-8b": ["roles": ["tool"], "budgeted": 5.1, "process_footprint": 3.4, "idle_s": 42,
                                        "unload_after_s": 300, "busy": 0]],
            ]],
        ]
        XCTAssertEqual(StatusFormat.modelsAndMemory(status), """
        3.40 GB of 12.0 GB model budget used · 9.80 GB available to macOS
        • qwen3-8b: tool · 3.40 GB · idle 42 s of 300 s
        Memory: core 0.21 GB · 9.80 GB free for macOS
        Core up 1 min 20 s, 2 client(s)
        """)
        XCTAssertEqual(StatusFormat.modelsAndMemory(["session": ["models": ["models": [:]]]]), "No models loaded.")
        XCTAssertEqual(StatusFormat.modelsAndMemory([:]), "No model information from the core.")
    }

    /// The Phase 6 log line said `route=?`: the reply's route is an object.
    func testReplyRoute() {
        XCTAssertEqual(ReplyRoute.name(["route": "tool", "categories": ["os"]]), "tool")
        XCTAssertEqual(ReplyRoute.name("chat"), "chat")
        XCTAssertEqual(ReplyRoute.name(nil), "?")
        XCTAssertEqual(ReplyRoute.name(NSNull()), "?")
    }
}
