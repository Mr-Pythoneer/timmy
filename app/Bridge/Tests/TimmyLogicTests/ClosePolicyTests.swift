import XCTest
@testable import TimmyLogic

final class ClosePolicyTests: XCTestCase {
    private func p(_ change: (inout ClosePolicy) -> Void) -> ClosePolicy { var c = ClosePolicy(); change(&c); return c }

    func testEscClosesWhateverIsShowing() {
        XCTAssertFalse(ClosePolicy().escapeCloses, "Esc in another app is not Timmy's business while Timmy is away")
        XCTAssertTrue(p { $0.barShown = true }.escapeCloses)
        XCTAssertTrue(p { $0.barShown = true; $0.running = true }.escapeCloses, "also in the middle of a task")
        XCTAssertTrue(p { $0.listening = true }.escapeCloses)
        XCTAssertTrue(p { $0.speaking = true }.escapeCloses)
        XCTAssertTrue(p { $0.cardShown = true }.escapeCloses)
    }

    func testEscBelongsToThePageDuringATakeover() {
        XCTAssertFalse(p { $0.barShown = true; $0.takeover = true; $0.cardShown = true }.escapeCloses)
    }

    func testNothingLeftNeedsEverythingToBeOver() {
        XCTAssertTrue(ClosePolicy().nothingLeft)
        let changes: [(inout ClosePolicy) -> Void] = [
            { $0.barShown = true }, { $0.listening = true }, { $0.speaking = true }, { $0.cardShown = true }, { $0.panelOpen = true },
            { $0.running = true }, { $0.needsYou = true }, { $0.takeover = true }, { $0.foreign = true }]
        for c in changes { XCTAssertFalse(p(c).nothingLeft) }
    }
}
