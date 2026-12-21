// swift-tools-version:6.0
// Timmy Bridge: the faceless app that holds macOS permissions and serves
// privileged operations to the Python core over a Unix socket.
// Phase 6 grows this into the full menu-bar Timmy.app; keep App/, Server/
// and Services/ separate so the UI can be added without touching the RPC layer.
import PackageDescription

let package = Package(
    name: "TimmyBridge",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(
            name: "TimmyBridge",
            path: "Sources/TimmyBridge",
            swiftSettings: [.swiftLanguageMode(.v5)],
            linkerSettings: [
                .linkedFramework("AppKit"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("Vision"),
            ]
        )
    ]
)
