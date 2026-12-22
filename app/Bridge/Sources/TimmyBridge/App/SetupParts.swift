import Foundation

/// The parts outside the app that Timmy needs. The welcome window shows what is missing, so a half-finished
/// installation says so up front instead of failing at the first request.
enum SetupParts {
    struct Part { let name: String; let ok: Bool; let step: Int }      // step = the chapter in SETUP.md

    static let modelFiles = ["qwen3.5-4b/Qwen3.5-4B-Q4_K_M.gguf", "lfm3-1.7b/LFM3-1.7B-Q4_K_M.gguf", "lfm3-vl-2b/LFM3-VL-2B-Q4_K_M.gguf",
                             "lfm3-vl-2b/mmproj-LFM3-VL-2B-Q8_0.gguf", "tts/kokoro/kokoro-v1.0.int8.onnx", "tts/kokoro/voices-v1.0.bin"]

    static func check(coreDir: String, timmy: String = Paths.timmy, uv: Bool = CoreCLI.uvPath != nil,
                      path: String = CoreCLI.childPath) -> [Part] {
        let fm = FileManager.default
        let missing = modelFiles.filter { !fm.fileExists(atPath: timmy + "/models/" + $0) }.count
        let browsers = (try? fm.contentsOfDirectory(atPath: timmy + "/ms-playwright")) ?? []
        return [
            Part(name: "uv", ok: uv, step: 2),
            Part(name: "llama.cpp", ok: path.split(separator: ":").contains { fm.isExecutableFile(atPath: $0 + "/llama-server") }, step: 2),
            Part(name: "the core", ok: fm.fileExists(atPath: coreDir + "/pyproject.toml"), step: 3),
            Part(name: "Timmy's browser", ok: browsers.contains { $0.hasPrefix("chromium-") }, step: 5),
            Part(name: missing == 0 ? "models" : "models (\(missing) of \(modelFiles.count) missing)", ok: missing == 0, step: 6),
        ]
    }

    static func text(_ parts: [Part]) -> String {
        let line = parts.map { ($0.ok ? "✓ " : "✕ ") + $0.name }.joined(separator: "    ")
        let steps = Set(parts.filter { !$0.ok }.map(\.step)).sorted().map(String.init)
        return steps.isEmpty ? line : line + "\nSee SETUP.md, step " + steps.joined(separator: " and ") + "."
    }
}
