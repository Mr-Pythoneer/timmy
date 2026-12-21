import AVFoundation
import Foundation

/// How a capture ended (mirrors VoiceKit's `VoiceResult.Reason`, contract §6).
enum VoiceEndReason: Equatable {
    case endpoint, maxLength, finished, cancelled, error(String)
}

struct VoiceEnd {
    let text: String
    let reason: VoiceEndReason
    let audioSeconds: Double
}

/// What the app needs from a voice capture. VoiceKit's `VoiceCapture` is wrapped
/// to this in VoiceKitAdapter.swift; `DryRunVoice` fakes it for tests.
/// All callbacks on the main queue; `onEnd` exactly once per `start()`.
protocol VoiceCapturing: AnyObject {
    var onPartial: ((String) -> Void)? { get set }
    var onLevel: ((Float) -> Void)? { get set }
    var onEnd: ((VoiceEnd) -> Void)? { get set }
    func start() throws
    func finish()
    func cancel()
}

/// `-voiceDryRun YES`: no microphone. Partials arrive over ~1 s, then the
/// fixed transcript "what's my battery at" ends the capture.
final class DryRunVoice: VoiceCapturing {
    static let transcript = "what's my battery at"
    var onPartial: ((String) -> Void)?
    var onLevel: ((Float) -> Void)?
    var onEnd: ((VoiceEnd) -> Void)?
    private var work: [DispatchWorkItem] = []
    private var current = ""
    private var ended = false
    private var startedAt = Date()

    func start() throws {
        startedAt = Date()
        let steps: [(Double, String)] = [(0.3, "what's"), (0.6, "what's my battery"), (0.85, Self.transcript)]
        for (t, text) in steps {
            let w = DispatchWorkItem { [weak self] in
                self?.current = text
                self?.onLevel?(0.4)
                self?.onPartial?(text)
            }
            work.append(w)
            DispatchQueue.main.asyncAfter(deadline: .now() + t, execute: w)
        }
        let endWork = DispatchWorkItem { [weak self] in self?.end(.endpoint, text: Self.transcript) }
        work.append(endWork)
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0, execute: endWork)
    }

    func finish() { end(.finished, text: current) }
    func cancel() { end(.cancelled, text: "") }

    private func end(_ reason: VoiceEndReason, text: String) {
        guard !ended else { return }
        ended = true
        work.forEach { $0.cancel() }
        work.removeAll()
        onEnd?(VoiceEnd(text: text, reason: reason, audioSeconds: Date().timeIntervalSince(startedAt)))
    }
}

/// Microphone permission without opening the mic (VoiceKit has the same as `MicPermission`).
enum MicAccess {
    static var status: AVAuthorizationStatus { AVCaptureDevice.authorizationStatus(for: .audio) }
    static func request(_ done: @escaping (Bool) -> Void) {
        AVCaptureDevice.requestAccess(for: .audio) { ok in DispatchQueue.main.async { done(ok) } }
    }
}
