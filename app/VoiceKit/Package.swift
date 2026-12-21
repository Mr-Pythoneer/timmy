// swift-tools-version:6.0
// VoiceKit: microphone (or file) -> 16 kHz mono -> energy endpointer + Apple SpeechAnalyzer/SpeechTranscriber.
// The Timmy app depends on it by path (docs/phase6-contracts.md §6). Apple frameworks only, no network deps.
import PackageDescription

let v5: [SwiftSetting] = [.swiftLanguageMode(.v5)]

let package = Package(
    name: "VoiceKit",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "VoiceKit", targets: ["VoiceKit"]),
        .executable(name: "voicekit-probe", targets: ["voicekit-probe"]),
    ],
    targets: [
        .target(
            name: "VoiceKit",
            path: "Sources/VoiceKit",
            swiftSettings: v5,
            linkerSettings: [
                .linkedFramework("Speech"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("CoreMedia"),
            ]
        ),
        .executableTarget(
            name: "voicekit-probe",
            dependencies: ["VoiceKit"],
            path: "Sources/voicekit-probe",
            swiftSettings: v5
        ),
        .testTarget(
            name: "VoiceKitTests",
            dependencies: ["VoiceKit"],
            path: "Tests/VoiceKitTests",
            swiftSettings: v5
        ),
    ]
)
