// swift-tools-version:6.0
// Phase 6 spike (PLAN risk 3): does SwiftUI Liquid Glass look "inactive"/foggy in a non-activating panel?
import PackageDescription
let package = Package(
    name: "GlassSpike",
    platforms: [.macOS("26.0")],
    targets: [.executableTarget(name: "GlassSpike", path: "Sources/GlassSpike",
                                swiftSettings: [.swiftLanguageMode(.v5)])]
)
