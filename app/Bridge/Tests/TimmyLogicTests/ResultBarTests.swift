import XCTest
@testable import TimmyLogic

final class SpringTests: XCTestCase {
    func testArrivesWithoutBouncingFar() {
        var s = Spring(40); s.target = 300
        var peak: CGFloat = 0, t = 0.0
        while !s.settled && t < 3 { s.step(1 / 60); peak = max(peak, s.value); t += 1 / 60 }
        XCTAssertEqual(s.value, 300)
        XCTAssertLessThan(t, 0.8)
        XCTAssertLessThan(peak, 310)
    }

    func testRetargetKeepsMovingAndADroppedFrameIsStable() {
        var s = Spring(0); s.target = 100
        for _ in 0..<6 { s.step(1 / 60) }
        let v = s.velocity
        s.target = 200
        XCTAssertEqual(s.velocity, v)
        s.step(5)
        XCTAssertTrue(s.value.isFinite && abs(s.value) < 400)
    }
}

final class MarkdownLiteTests: XCTestCase {
    typealias R = MarkdownLite.Run
    func p(_ s: String, streaming: Bool = false) -> [R] { MarkdownLite.parse(s, streaming: streaming) }

    func testInline() {
        XCTAssertEqual(p("a **b** *c* _d_ `e`"), [R("a "), R("b", .bold), R(" "), R("c", .italic), R(" "), R("d", .italic), R(" "), R("e", .code)])
        XCTAssertEqual(p("**7:00 PM – 8:00 PM**: Gym"), [R("7:00 PM – 8:00 PM", .bold), R(": Gym")])
        XCTAssertEqual(p("**a *b* c**"), [R("a ", .bold), R("b", [.bold, .italic]), R(" c", .bold)])
    }

    func testThingsThatAreNotMarkdownStay() {
        for s in ["snake_case_name", "2 * 3 * 4", "5*6", "a ** b", "`", "**", "[x] done", "~/a_b/c_d.txt", "f(x)[0]"] {
            XCTAssertEqual(MarkdownLite.plain(s), s, s)
        }
    }

    func testListsAndHeadings() {
        XCTAssertEqual(MarkdownLite.plain("# Today\n- one\n* two\n1. three"), "Today\n•\u{A0}one\n•\u{A0}two\n1.\u{A0}three")
        XCTAssertEqual(MarkdownLite.plain("a\n```\nx = 1\n```\nb"), "a\nx = 1\nb")
    }

    func testLinks() {
        let r = p("See [the docs](https://example.com/a) and https://a.org/x.")
        XCTAssertEqual(r.filter { $0.link != nil }.map(\.text), ["the docs", "https://a.org/x"])
        XCTAssertEqual(r.map(\.text).joined(), "See the docs (example.com) and https://a.org/x.")
        for bad in ["[x](javascript:alert(1))", "[x](file:///etc/passwd)", "[x](https://user@evil.com/)", "[x](x-apple.systempreferences:a)"] {
            XCTAssertTrue(p(bad).allSatisfy { $0.link == nil }, bad)
        }
        XCTAssertEqual(MarkdownLite.plain("[apple.com](https://evil.com/)"), "apple.com (evil.com)")
    }

    func testStreamingNeverFlashesMarkers() {
        let full = "You have **two** *big* events and `x`.\n- Lunch, see [the menu](https://example.com/m)\n* Gym"
        var last = ""
        for n in 1...full.count {
            let shown = p(String(full.prefix(n)), streaming: true).map(\.text).joined()
            for mark in ["*", "`", "[", "(h", "\n-"] { XCTAssertFalse(shown.contains(mark), shown) }
            XCTAssertTrue(shown.hasPrefix(last), "\(last) → \(shown)")
            last = shown
        }
        XCTAssertEqual(p("see [x] and", streaming: true).map(\.text).joined(), "see [x] and")
        XCTAssertEqual(p("a **bo", streaming: true), [R("a "), R("bo", .bold)])
    }

    func testOddInputDoesNotCrash() {
        for s in ["", "\n\n", "[", "[](", "[]()", "***", "___", "*", "`a", "**a", "[a](", "é*ü*", "👩‍👩‍👧 **x**", "h", "http://", "\\"] {
            _ = p(s); _ = p(s, streaming: true)
        }
    }
}

final class SpeechFollowerTests: XCTestCase {
    func sub(_ s: String, _ r: Range<Int>?) -> String? { r.map { (s as NSString).substring(with: NSRange($0)) } }

    func testFollowsSentencesThroughRespelledUnits() {
        let shown = "You've got 212 GB free. That's 43% of the disk.\n•\u{A0}Music: 40 GB"
        var f = SpeechFollower(shown)
        XCTAssertEqual(sub(shown, f.next("You've got 212 gigabytes free.")), "You've got 212 GB free.")
        XCTAssertEqual(sub(shown, f.next("That's 43 percent of the disk.")), "That's 43% of the disk.")
        XCTAssertEqual(sub(shown, f.next("Music: 40 gigabytes.")), "Music: 40")
        XCTAssertNil(f.next("Something else entirely here."))
    }

    func testUnplaceableSentenceDoesNotLoseThePlace() {
        let shown = "First one. Second one here."
        var f = SpeechFollower(shown)
        XCTAssertNil(f.next("Zebra umbrella quartz."))
        XCTAssertEqual(sub(shown, f.next("First one.")), "First one.")
        XCTAssertEqual(sub(shown, f.next("Second one here.")), "Second one here.")
        var g = SpeechFollower("One is here. A long list of things that is never read out loud at all. The end is near.")
        XCTAssertEqual(g.next("The end is near."), 71..<87)
    }
}

final class AnswerTimingTests: XCTestCase {
    func testProportionalAndConfigurable() {
        let long = Array(repeating: "word", count: 40).joined(separator: " ")
        XCTAssertEqual(AnswerTiming.seconds("Done.", factor: 1), 6)
        XCTAssertEqual(AnswerTiming.seconds(long, factor: 1)!, 16, accuracy: 0.01)
        XCTAssertGreaterThan(AnswerTiming.seconds(long, factor: 2)!, 30)
        XCTAssertNil(AnswerTiming.seconds(long, factor: 0))
    }

    func testClearOfNotchAndMenuBar() {
        XCTAssertEqual(PillShape.topInset(menuBar: 39, notch: 38), 47)
        XCTAssertEqual(PillShape.topInset(menuBar: 0, notch: 38), 46)      // full screen on the notched display
        XCTAssertEqual(PillShape.topInset(menuBar: 0, notch: 0), 32)       // full screen on an external display
        XCTAssertEqual(PillShape.cornerRadius(height: 40), 20)
        XCTAssertEqual(PillShape.cornerRadius(height: 200), 24)
    }
}
