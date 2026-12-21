// swift-tools-version:6.0
// timmy-stt: on-device English speech-to-text with SpeechAnalyzer + SpeechTranscriber
// (macOS 26). The Python core calls it as a subprocess (file / stream / check).
import PackageDescription

let package = Package(
    name: "TimmySTT",
    platforms: [.macOS("26.0")],
    targets: [
        .executableTarget(
            name: "timmy-stt",
            path: "Sources/timmy-stt",
            swiftSettings: [.swiftLanguageMode(.v5)],
            linkerSettings: [
                .linkedFramework("Speech"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("CoreMedia"),
                // Embed Info.plist in the Mach-O so TCC/Speech see a bundle id and usage strings.
                .unsafeFlags(["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                              "-Xlinker", "__info_plist", "-Xlinker", Context.packageDirectory + "/Info.plist"]),
            ]
        )
    ]
)
