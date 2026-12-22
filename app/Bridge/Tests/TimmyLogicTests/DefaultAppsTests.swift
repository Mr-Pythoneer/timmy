import XCTest
@testable import TimmyLogic

final class DefaultAppsTests: XCTestCase {
    func testAMissingOrBrokenFileMeansTheMacsOwnApps() {
        for bad in [nil, "{", "[]", #"{"calendar":3,"claude":"x","notes":"notes","names":[1]}"#] {
            XCTAssertEqual(DefaultApps(json: bad.map { Data($0.utf8) }), DefaultApps())
        }
    }

    func testSavingAndLoadingGivesTheSame() {
        var d = DefaultApps()
        d.ledger = true; d.claude = "code"; d.links = "Zen"; d.apps = ["notes": "Trilium Notes", "music": "Spotify"]
        d.names = [.init(name: "homework site", target: "https://example.com/hw"), .init(name: "my game", target: "Steam")]
        XCTAssertEqual(DefaultApps(json: d.json), d)
    }

    func testUnfinishedNamesAreNotSaved() {
        var d = DefaultApps()
        d.names = [.init(name: "", target: "Steam"), .init(name: "secret", target: "file:///etc/passwd"), .init(name: "My  Site", target: "example.com/a")]
        XCTAssertEqual(DefaultApps(json: d.json).names, [.init(name: "my site", target: "https://example.com/a")])
    }

    func testProblems() {
        func p(_ t: String, name: String = "thing") -> String? { DefaultApps.problem(.init(name: name, target: t)) { $0 == "Steam" } }
        for ok in ["Steam", "Steam.app", "https://example.com", "example.com", "spotify:playlist:1", "ledger://open"] { XCTAssertNil(p(ok), ok) }
        for bad in ["", "Steem", "file:///etc", "JavaScript:alert(1)", "https://", "http:x", "spotify:", "https://a b.com"] { XCTAssertNotNil(p(bad), bad) }
        XCTAssertNotNil(p("Steam", name: "x"))
    }
}
