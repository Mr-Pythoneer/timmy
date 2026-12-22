// swift-tools-version:6.0
// Timmy.app: the always-running menu-bar app (dot, hotkeys, transient UI) that
// also holds macOS permissions and serves privileged operations to the Python
// core over ~/.timmy/run/bridge.sock (the "bridge", unchanged since Phase 2).
//
// Layout: Sources/TimmyBridge (the app; App/ UI + glue, Server/ + Services/ the
// bridge RPC), Sources/TimmyLogic (pure, unit-tested: hotkeys, core wire format,
// agent state machine), Tests/TimmyLogicTests (`swift test`).
import PackageDescription

let package = Package(
    name: "Timmy",
    // macOS 26: VoiceKit (SpeechAnalyzer) needs it, and a package can't depend on
    // one with a newer minimum than its own.
    platforms: [.macOS("26.0")],
    products: [
        .executable(name: "Timmy", targets: ["Timmy"]),
    ],
    dependencies: [
        // VOICEKIT (enable at merge, see App/VoiceKitAdapter.swift):
        .package(path: "../VoiceKit"),
    ],
    targets: [
        .target(
            name: "TimmyLogic",
            path: "Sources/TimmyLogic",
            swiftSettings: [.swiftLanguageMode(.v5)]
        ),
        .executableTarget(
            name: "Timmy",
            dependencies: [
                "TimmyLogic",
                // VOICEKIT (enable at merge):
                .product(name: "VoiceKit", package: "VoiceKit"),
            ],
            path: "Sources/TimmyBridge",
            swiftSettings: [.swiftLanguageMode(.v5)],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("EventKit"),
                .linkedFramework("QuartzCore"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("ServiceManagement"),
                .linkedFramework("Vision"),
            ]
        ),
        .testTarget(
            name: "TimmyLogicTests",
            dependencies: ["TimmyLogic"],
            path: "Tests/TimmyLogicTests",
            swiftSettings: [.swiftLanguageMode(.v5)]
        ),
    ]
)
