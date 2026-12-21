import XCTest
@testable import VoiceKit

final class FixTimesTests: XCTestCase {
    func testPythonCases() {   // test_voice.py::test_apple_times_become_clock_times
        XCTAssertEqual(fixTimes("schedule a meeting at 930 tomorrow"), "schedule a meeting at 9:30 tomorrow")
        XCTAssertEqual(fixTimes("wake me at 7.15"), "wake me at 7:15")
        XCTAssertEqual(fixTimes("I have 930 points"), "I have 930 points")
        XCTAssertEqual(fixTimes("at 2015 we moved"), "at 20:15 we moved")     // ambiguous, read as a time
        XCTAssertEqual(fixTimes("at 999"), "at 999")
    }

    func testMoreCases() {
        XCTAssertEqual(fixTimes("Remind me at 930."), "Remind me at 9:30.")
        XCTAssertEqual(fixTimes("from 9.30 to 1045"), "from 9:30 to 10:45")
        XCTAssertEqual(fixTimes("By 1205 please"), "By 12:05 please")         // case-insensitive, keeps the word
        XCTAssertEqual(fixTimes("until  615"), "until  6:15")                 // keeps the spacing
        XCTAssertEqual(fixTimes("at 12345"), "at 12345")                       // (?!\d)
        XCTAssertEqual(fixTimes("at 2460"), "at 2460")                         // hour 24 invalid
        XCTAssertEqual(fixTimes("bat 930"), "bat 930")                         // \b
        XCTAssertEqual(fixTimes("for 30 minutes"), "for 30 minutes")           // needs 3–4 digits
        XCTAssertEqual(fixTimes(""), "")
        XCTAssertEqual(fixTimes("Set a timer for 10 minutes at 7.05 and 8.45"), "Set a timer for 10 minutes at 7:05 and 8.45")
    }
}
