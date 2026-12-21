import XCTest
@testable import TimmyLogic

final class PopupSpotTests: XCTestCase {
    let screen = CGRect(x: 0, y: 0, width: 1710, height: 1112)
    let visible = CGRect(x: 0, y: 0, width: 1710, height: 1073)
    let top: CGFloat = 1065
    let size = CGSize(width: 560, height: 80)

    func testDefaultIsTopCenter() {
        let f = PopupSpot.frame(size: size, spot: nil, screen: screen, visible: visible, top: top)
        XCTAssertEqual(f, CGRect(x: 575, y: 985, width: 560, height: 80))
    }

    func testRoundTripAndGrowthKeepsTheTopEdge() {
        let dropped = CGRect(x: 40, y: 300, width: 560, height: 80)
        let spot = PopupSpot.from(dropped, screen: screen, top: top)
        XCTAssertEqual(PopupSpot.frame(size: size, spot: spot, screen: screen, visible: visible, top: top), dropped)
        let taller = PopupSpot.frame(size: CGSize(width: 560, height: 200), spot: spot, screen: screen, visible: visible, top: top)
        XCTAssertEqual(taller.maxY, dropped.maxY)
    }

    func testDropNearTheUsualPlaceSnapsBack() {
        XCTAssertNil(PopupSpot.from(CGRect(x: 590, y: 975, width: 560, height: 80), screen: screen, top: top))
        XCTAssertNotNil(PopupSpot.from(CGRect(x: 620, y: 985, width: 560, height: 80), screen: screen, top: top))
    }

    func testAlwaysOnScreenAlsoOnASmallerOffsetDisplay() {
        let s = CGRect(x: -1280, y: 200, width: 1280, height: 720), v = CGRect(x: -1280, y: 200, width: 1280, height: 696)
        for spot in [PopupSpot(dx: 5000, dy: 5000), PopupSpot(dx: -5000, dy: -50), PopupSpot(dx: 575, dy: 1000)] {
            let f = PopupSpot.frame(size: size, spot: spot, screen: s, visible: v, top: 888)
            XCTAssertTrue(v.contains(f), "\(f)")
        }
    }

    func testCardClearsTheBar() {
        let bar = CGRect(x: 575, y: 985, width: 560, height: 80)
        let card = CGRect(x: 635, y: 900, width: 440, height: 160)
        XCTAssertEqual(PopupSpot.avoid(card, bar: bar, visible: visible).maxY, 975)
        let low = CGRect(x: 575, y: 10, width: 560, height: 80)
        XCTAssertEqual(PopupSpot.avoid(CGRect(x: 600, y: 4, width: 440, height: 160), bar: low, visible: visible).minY, 100)
        let far = CGRect(x: 0, y: 4, width: 440, height: 160)
        XCTAssertEqual(PopupSpot.avoid(far, bar: bar, visible: visible), far)
    }
}
