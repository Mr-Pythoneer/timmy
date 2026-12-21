import XCTest
@testable import TimmyLogic

/// Replays recorded core traffic (docs/ipc.md shapes) through the wire parser
/// and the state machine, one line per tick, and returns the dot state after each line.
private struct Replay {
    var sm = AgentStateMachine()
    var t = 0.0
    var states: [DotState] = []

    init(conn: Int = 3) { sm.myConn = conn }

    mutating func feed(_ ndjson: String, step: Double = 0.1) {
        var splitter = LineSplitter()
        let lines = try! splitter.append(Data((ndjson + "\n").utf8))
        for line in lines {
            t += step
            switch CoreMessage.parse(line) {
            case .event(let name, let data, let req, let origin):
                sm.event(name, data: data, req: req, origin: origin, now: t)
            case .reply(let id, let ok, _, let code, _):
                sm.reply(id: id, ok: ok, errorCode: code, now: t)
            case .invalid(let why):
                XCTFail("invalid line: \(why)")
            }
            states.append(sm.state(now: t))
        }
    }

    var now: DotState { sm.state(now: t) }
}

final class WireTests: XCTestCase {
    func testSplitterHandlesPartialLines() throws {
        var s = LineSplitter()
        XCTAssertEqual(try s.append(Data("{\"a\":1}\n{\"b\"".utf8)).count, 1)
        let rest = try s.append(Data(":2}\n\n".utf8))
        XCTAssertEqual(rest.count, 1)
        XCTAssertEqual(String(data: rest[0], encoding: .utf8), "{\"b\":2}")
    }

    func testParseReplyEventAndUnknownFields() {
        if case .reply(let id, let ok, let result, let code, _) = CoreMessage.parse(Data(
            #"{"v":1,"id":7,"ok":true,"result":{"text":"hi","new_field":[1,2]},"extra":"ignored"}"#.utf8)) {
            XCTAssertEqual(id, 7); XCTAssertTrue(ok); XCTAssertEqual(result["text"] as? String, "hi"); XCTAssertNil(code)
        } else { XCTFail() }

        if case .reply(_, let ok, _, let code, let msg) = CoreMessage.parse(Data(
            #"{"v":1,"id":7,"ok":false,"error":{"code":"busy","message":"already"}}"#.utf8)) {
            XCTAssertFalse(ok); XCTAssertEqual(code, "busy"); XCTAssertEqual(msg, "already")
        } else { XCTFail() }

        if case .event(let name, let data, let req, let origin) = CoreMessage.parse(Data(
            #"{"v":1,"event":"tool_call","data":{"tool":"fs_list","args":{"path":"~"}},"req":7,"origin":1,"zzz":true}"#.utf8)) {
            XCTAssertEqual(name, "tool_call"); XCTAssertEqual(data["tool"] as? String, "fs_list")
            XCTAssertEqual(req, 7); XCTAssertEqual(origin, 1)
        } else { XCTFail() }

        if case .event(_, _, let req, let origin) = CoreMessage.parse(Data(#"{"v":1,"event":"shutdown","data":{"reason":"idle"},"req":null}"#.utf8)) {
            XCTAssertNil(req); XCTAssertNil(origin)
        } else { XCTFail() }

        if case .invalid = CoreMessage.parse(Data("[1,2]".utf8)) {} else { XCTFail() }
        if case .invalid = CoreMessage.parse(Data(#"{"v":2,"event":"x"}"#.utf8)) {} else { XCTFail() }
        if case .invalid = CoreMessage.parse(Data("not json".utf8)) {} else { XCTFail() }
    }

    func testRequestEncoding() throws {
        let d = CoreMessage.request(id: 4, method: "handle", params: ["text": "hi", "modality": "voice", "muted": true])
        XCTAssertEqual(d.last, 0x0A)
        let obj = try JSONSerialization.jsonObject(with: d.dropLast()) as! [String: Any]
        XCTAssertEqual(obj["v"] as? Int, 1)
        XCTAssertEqual(obj["id"] as? Int, 4)
        XCTAssertEqual(obj["method"] as? String, "handle")
        XCTAssertEqual((obj["params"] as? [String: Any])?["muted"] as? Bool, true)
        let ping = try JSONSerialization.jsonObject(with: CoreMessage.request(id: 1, method: "ping", params: nil).dropLast()) as! [String: Any]
        XCTAssertNil(ping["params"])
    }

    func testEventText() {
        XCTAssertEqual(EventText.logLine(event: "route", data: ["route": "tool", "categories": ["os"]]), "route: tool (os)")
        XCTAssertEqual(EventText.logLine(event: "tool_call", data: ["tool": "disk_usage", "args": [:]]), "→ disk_usage ")
        XCTAssertEqual(EventText.logLine(event: "tool_result", data: ["ok": true, "output": "212 GB free"]), "✓ 212 GB free")
        XCTAssertNil(EventText.logLine(event: "chat_token", data: ["text": "hi"]))
        XCTAssertNil(EventText.logLine(event: "brand_new_event", data: [:]))
        XCTAssertEqual(EventText.status(event: "tool_call", data: ["tool": "disk_usage"]), "Using disk usage…")
        XCTAssertEqual(EventText.clip("abcdef", 4), "abc…")
    }
}

final class AgentStateMachineTests: XCTestCase {
    func testIdleByDefault() {
        let sm = AgentStateMachine()
        XCTAssertEqual(sm.state(now: 0), .idle)
        XCTAssertNil(sm.nextDeadline(now: 0))
    }

    /// The disk-usage example from docs/ipc.md, as our own voice request.
    func testToolRequestThenSpeech() {
        var r = Replay()
        r.sm.micOpened()
        XCTAssertEqual(r.now, .listening)
        r.sm.micClosed()
        r.sm.handleSent(id: 7)
        XCTAssertEqual(r.now, .thinking)
        r.feed("""
        {"v":1,"event":"route","data":{"route":"tool","categories":["os"],"source":"rules","confidence":0.95},"req":7,"origin":3}
        {"v":1,"event":"tool_call","data":{"tool":"disk_usage","args":{}},"req":7,"origin":3}
        {"v":1,"event":"tool_result","data":{"ok":true,"output":"212 GB free of 494 GB"},"req":7,"origin":3}
        {"v":1,"event":"final","data":{"summary":"212 GB free"},"req":7,"origin":3}
        {"v":1,"id":7,"ok":true,"result":{"text":"You've got 212 GB free.","spoken":true}}
        {"v":1,"event":"speech_start","data":{"text":"You've got 212 GB free.","req":7},"req":7,"origin":3}
        {"v":1,"event":"speech_end","data":{"req":7,"stopped":false,"stop_latency_s":null,"first_audio_s":0.4},"req":7,"origin":3}
        """)
        XCTAssertEqual(r.states, [.thinking, .acting, .thinking, .thinking, .idle, .speaking, .idle])
        XCTAssertTrue(r.sm.coreIdle(now: r.t))
    }

    func testChatPathStaysThinkingThroughTokens() {
        var r = Replay()
        r.sm.handleSent(id: 1)
        r.feed("""
        {"v":1,"event":"route","data":{"route":"chat"},"req":1,"origin":3}
        {"v":1,"event":"chat_token","data":{"text":"Hel"},"req":1,"origin":3}
        {"v":1,"event":"chat_token","data":{"text":"lo"},"req":1,"origin":3}
        {"v":1,"id":1,"ok":true,"result":{"text":"Hello","final":null}}
        """)
        XCTAssertEqual(r.states, [.thinking, .thinking, .thinking, .idle])
    }

    func testConfirmationIsNeedsYouAndBeatsActing() {
        var r = Replay()
        r.sm.handleSent(id: 2)
        r.feed("""
        {"v":1,"event":"tool_call","data":{"tool":"fs_trash","args":{"path":"~/x"}},"req":2,"origin":3}
        {"v":1,"event":"decision","data":{"action":"ask","tier":2,"rule":"trash"},"req":2,"origin":3}
        {"v":1,"event":"confirm","data":{"confirm_id":"9f1c","plain":"Move x to the Trash","tier":2,"require_click":false,"timeout_s":20},"req":2,"origin":3}
        {"v":1,"event":"confirm_closed","data":{"confirm_id":"9f1c","allow":true,"by":"answered"},"req":2,"origin":3}
        {"v":1,"event":"confirm","data":{"approved":true},"req":2,"origin":3}
        {"v":1,"event":"tool_result","data":{"ok":true,"output":"moved"},"req":2,"origin":3}
        {"v":1,"id":2,"ok":true,"result":{"text":"Done."}}
        """)
        XCTAssertEqual(r.states, [.acting, .acting, .needsYou, .acting, .acting, .thinking, .idle])
    }

    func testLoopNoteConfirmIsNotAnAsk() {
        var r = Replay()
        r.sm.handleSent(id: 2)
        r.feed(#"{"v":1,"event":"confirm","data":{"approved":false},"req":2,"origin":3}"#)
        XCTAssertEqual(r.now, .thinking)
        XCTAssertTrue(r.sm.openConfirms.isEmpty)
    }

    func testTakeoverAndNeedsUser() {
        var r = Replay()
        r.sm.handleSent(id: 5)
        r.feed("""
        {"v":1,"event":"tool_call","data":{"tool":"browser_click"},"req":5,"origin":3}
        {"v":1,"event":"tool_result","data":{"ok":false,"output":"login wall"},"req":5,"origin":3}
        {"v":1,"event":"needs_user","data":{"reason":"log in","url":"https://example.test"},"req":5,"origin":3}
        {"v":1,"event":"takeover_request","data":{"takeover_id":"0c55","reason":"log in","url":"https://example.test","timeout_s":600},"req":5,"origin":3}
        {"v":1,"event":"takeover_closed","data":{"takeover_id":"0c55","handed_back":true,"by":"handed_back"},"req":5,"origin":3}
        {"v":1,"event":"takeover","data":{"handed_back":true},"req":5,"origin":3}
        {"v":1,"id":5,"ok":true,"result":{"text":"Logged in."}}
        """)
        XCTAssertEqual(r.states, [.acting, .thinking, .needsYou, .needsYou, .thinking, .thinking, .idle])
    }

    func testErrorReplyShowsErrorBriefly() {
        var r = Replay()
        r.sm.handleSent(id: 3)
        r.feed(#"{"v":1,"id":3,"ok":false,"error":{"code":"internal","message":"RuntimeError: boom"}}"#)
        XCTAssertEqual(r.now, .error)
        XCTAssertEqual(r.sm.nextDeadline(now: r.t)!, r.t + 2.5, accuracy: 1e-9)
        XCTAssertEqual(r.sm.state(now: r.t + 2.4), .error)
        XCTAssertEqual(r.sm.state(now: r.t + 2.6), .idle)
        XCTAssertNil(r.sm.nextDeadline(now: r.t + 2.6))
    }

    func testStoppedReplyIsNotAnError() {
        var r = Replay()
        r.sm.handleSent(id: 3)
        r.feed(#"{"v":1,"id":3,"ok":false,"error":{"code":"stopped","message":"stopped before it finished"}}"#)
        XCTAssertEqual(r.now, .idle)
    }

    func testErrorEventMidRunWaitsBehindThinking() {
        var r = Replay()
        r.sm.handleSent(id: 4)
        r.feed("""
        {"v":1,"event":"error","data":{"where":"tool","error":"timeout"},"req":4,"origin":3}
        {"v":1,"id":4,"ok":true,"result":{"text":"Partly done."}}
        """, step: 0.5)
        XCTAssertEqual(r.states, [.thinking, .error])
        XCTAssertEqual(r.sm.state(now: r.t + 2.1), .idle)  // 2.5 s after the error event, not the reply
    }

    func testNewRequestClearsError() {
        var sm = AgentStateMachine()
        sm.spawnFailed(now: 0)
        XCTAssertEqual(sm.state(now: 1), .error)
        sm.handleSent(id: 9)
        XCTAssertEqual(sm.state(now: 1), .thinking)
    }

    func testRepliesForOtherIdsAreIgnored() {
        var r = Replay()
        r.sm.handleSent(id: 8)
        r.feed(#"{"v":1,"id":99,"ok":false,"error":{"code":"internal","message":"x"}}"#)
        XCTAssertEqual(r.now, .thinking)
    }

    func testPriorityNeedsYouOverSpeakingOverListening() {
        var sm = AgentStateMachine()
        sm.micOpened()
        sm.event("speech_start", data: ["text": "hi"], req: 1, origin: nil, now: 0)
        XCTAssertEqual(sm.state(now: 0), .speaking)
        sm.event("confirm", data: ["confirm_id": "a"], req: 1, origin: nil, now: 0)
        XCTAssertEqual(sm.state(now: 0), .needsYou)
        sm.event("confirm_closed", data: ["confirm_id": "a"], req: 1, origin: nil, now: 0)
        sm.event("speech_end", data: ["stopped": true], req: 1, origin: nil, now: 0)
        XCTAssertEqual(sm.state(now: 0), .listening)
        sm.micClosed()
        XCTAssertEqual(sm.state(now: 0), .idle)
    }

    func testForeignRequestFromCLI() {
        var r = Replay(conn: 3)
        r.feed("""
        {"v":1,"event":"route","data":{"route":"tool"},"req":1,"origin":5}
        {"v":1,"event":"tool_call","data":{"tool":"fs_list"},"req":1,"origin":5}
        {"v":1,"event":"tool_result","data":{"ok":true,"output":"…"},"req":1,"origin":5}
        {"v":1,"event":"final","data":{"summary":"listed"},"req":1,"origin":5}
        """)
        XCTAssertEqual(r.states, [.thinking, .acting, .thinking, .idle])
    }

    func testForeignRequestGoesQuiet() {
        var r = Replay(conn: 3)
        r.feed(#"{"v":1,"event":"plan","data":{"text":"…"},"req":1,"origin":5}"#)
        XCTAssertEqual(r.now, .thinking)
        XCTAssertFalse(r.sm.coreIdle(now: r.t))
        XCTAssertEqual(r.sm.nextDeadline(now: r.t)!, r.t + 15, accuracy: 1e-9)
        XCTAssertEqual(r.sm.state(now: r.t + 16), .idle)
    }

    func testDisconnectMidRunIsAnErrorAndClearsEverything() {
        var r = Replay()
        r.sm.handleSent(id: 1)
        r.feed(#"{"v":1,"event":"confirm","data":{"confirm_id":"z","plain":"x"},"req":1,"origin":3}"#)
        XCTAssertEqual(r.now, .needsYou)
        r.sm.disconnected(now: r.t)
        XCTAssertEqual(r.now, .error)
        XCTAssertTrue(r.sm.coreIdle(now: r.t))
    }

    func testShutdownEvent() {
        var r = Replay()
        r.feed(#"{"v":1,"event":"speech_start","data":{"text":"x"},"req":null}"#)
        XCTAssertEqual(r.now, .speaking)
        r.feed(#"{"v":1,"event":"shutdown","data":{"reason":"idle"},"req":null}"#)
        XCTAssertEqual(r.now, .idle)
    }

    func testUnknownEventsAreIgnored() {
        var r = Replay()
        r.feed(#"{"v":1,"event":"brand_new_kind","data":{"x":1},"req":null}"#)
        XCTAssertEqual(r.now, .idle)
    }

    func testDotStateNames() {
        XCTAssertEqual(DotState.named("needs_you"), .needsYou)
        XCTAssertEqual(DotState.named("needs-you"), .needsYou)
        XCTAssertEqual(DotState.named("Speaking"), .speaking)
        XCTAssertNil(DotState.named("bogus"))
        XCTAssertEqual(DotState.allCases.count, 7)
    }

    func testVoiceKeyPolicy() {
        XCTAssertEqual(VoiceKeyPolicy.action(for: .idle), .startListening)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .error), .startListening)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .listening), .finishListening)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .speaking), .stopSpeech)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .thinking), .ignore)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .acting), .ignore)
        XCTAssertEqual(VoiceKeyPolicy.action(for: .needsYou), .ignore)
    }
}
