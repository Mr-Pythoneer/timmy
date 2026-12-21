// VoiceKit adapter (contract §6). VoiceKit (app/VoiceKit) is built in parallel
// and is not linked yet. To enable it at merge, uncomment the two lines marked
// "VOICEKIT" in app/Bridge/Package.swift:
//     .package(path: "../VoiceKit"),
//     .product(name: "VoiceKit", package: "VoiceKit"),
// Nothing in this file needs editing: `canImport(VoiceKit)` turns the real
// capture on, and without it the voice key says voice input isn't built in
// (use `-voiceDryRun YES` to test the flow without a microphone).

#if canImport(VoiceKit)
import VoiceKit

final class VoiceKitCapture: VoiceCapturing {
    private let capture = VoiceCapture()
    var onPartial: ((String) -> Void)? { didSet { capture.onPartial = onPartial } }
    var onLevel: ((Float) -> Void)? { didSet { capture.onLevel = onLevel } }
    var onEnd: ((VoiceEnd) -> Void)? {
        didSet {
            capture.onEnd = { [weak self] r in
                let reason: VoiceEndReason
                switch r.reason {
                case .endpoint: reason = .endpoint
                case .maxLength: reason = .maxLength
                case .finished: reason = .finished
                case .cancelled: reason = .cancelled
                case .error(let m): reason = .error(m)
                }
                self?.onEnd?(VoiceEnd(text: r.text, reason: reason, audioSeconds: r.audioSeconds))
            }
        }
    }

    func start() throws { try capture.start(source: .microphone) }
    func finish() { capture.finish() }
    func cancel() { capture.cancel() }
}

func makeRealVoiceCapture() -> VoiceCapturing? { VoiceKitCapture() }
let voiceKitLinked = true
#else
func makeRealVoiceCapture() -> VoiceCapturing? { nil }
let voiceKitLinked = false
#endif
