import AVFoundation
import Foundation
import Speech

let usage = """
usage:
  timmy-stt check [--locale en-US]
  timmy-stt file <path> [--json] [--locale en-US]
  timmy-stt stream [--rate 16000] [--chunk-ms 100] [--fast] [--locale en-US]

file    transcribe an audio file (any rate/format AVAudioFile reads); with --json
        print {"text","elapsed_s","prepare_s","audio_s","engine","locale"}, else the text.
stream  read raw little-endian Int16 mono PCM at --rate from stdin as it arrives;
        print one JSON line per change {"partial","t"} and at EOF
        {"text","finalize_s","audio_s","engine","locale"}. --fast adds the
        fastResults reporting option (quicker, rougher partials).
check   report whether the model for the locale is installed; exit 3 if not.
        Never downloads anything.

exit codes: 0 ok, 1 runtime error, 2 usage, 3 model asset missing / locale unsupported
"""

@main
struct TimmySTT {
    static func main() async {
        var args = Array(CommandLine.arguments.dropFirst())
        guard let cmd = args.first else { fail(.usage(usage)) }
        args.removeFirst()
        let opts = Options(args)
        do {
            switch cmd {
            case "check": try await check(opts)
            case "file": try await file(opts)
            case "stream": try await stream(opts)
            case "-h", "--help", "help": print(usage); exit(0)
            default: throw CLIError.usage(usage)
            }
            exit(0)
        } catch let e as CLIError {
            fail(e)
        } catch {
            emit(["error": "\(error)", "engine": "apple"])
            FileHandle.standardError.write(Data("timmy-stt: \(error)\n".utf8))
            exit(1)
        }
    }

    // MARK: check

    static func check(_ o: Options) async throws {
        let requested = Locale(identifier: o.locale)
        let supported = await SpeechTranscriber.supportedLocale(equivalentTo: requested)
        let installed = await SpeechTranscriber.installedLocales.map { $0.identifier(.bcp47) }.sorted()
        let reserved = await AssetInventory.reservedLocales.map { $0.identifier(.bcp47) }.sorted()
        var out: [String: Any] = [
            "engine": "apple",
            "locale": supported?.identifier(.bcp47) ?? o.locale,
            "transcriber_available": SpeechTranscriber.isAvailable,
            "locale_supported": supported != nil,
            "installed_locales": installed,
            "reserved_locales": reserved,
            "max_reserved_locales": AssetInventory.maximumReservedLocales,
            // SpeechAnalyzer itself does not consult this; reported for the record.
            "sfspeech_authorization": authName(SFSpeechRecognizer.authorizationStatus()),
        ]
        var assetOK = false
        if let supported {
            let t = SpeechTranscriber(locale: supported, preset: .transcription)
            let asset = await Session.assetState(t, locale: supported)
            out["asset_status"] = asset.status          // AssetInventory.status for this app
            out["in_installed_locales"] = asset.inInstalledLocales
            assetOK = asset.usable
            if let f = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [t]) {
                out["analyzer_format"] = describe(f)
            }
        }
        out["ok"] = assetOK
        if !assetOK {
            out["message"] = supported == nil
                ? CLIError.unsupported(o.locale).description
                : CLIError.assetMissing(supported!.identifier(.bcp47), out["asset_status"] as? String ?? "?").description
        }
        emit(out)
        if !assetOK { exit(3) }
    }

    // MARK: file

    static func file(_ o: Options) async throws {
        guard let path = o.positional.first else { throw CLIError.usage(usage) }
        let url = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        let audio: AVAudioFile
        do { audio = try AVAudioFile(forReading: url) } catch {
            throw CLIError.audio("cannot open \(url.path): \(error.localizedDescription)")
        }
        let fmt = audio.processingFormat
        let audioS = Double(audio.length) / fmt.sampleRate

        let session = try await Session.make(localeID: o.locale, reporting: [])
        let t0 = Date()
        try await session.start()
        let tStart = Date()
        let chunk: AVAudioFrameCount = AVAudioFrameCount(fmt.sampleRate) // 1 s per read
        while audio.framePosition < audio.length {
            guard let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: chunk) else {
                throw CLIError.audio("buffer alloc failed")
            }
            try audio.read(into: buf, frameCount: chunk)
            if buf.frameLength == 0 { break }
            try session.feed(buf)
        }
        let text = try await session.finish()
        let tEnd = Date()
        if o.json {
            emit(["text": text,
                  "elapsed_s": r3(tEnd.timeIntervalSince(tStart)),
                  "prepare_s": r3(tStart.timeIntervalSince(t0)),
                  "audio_s": r3(audioS),
                  "engine": "apple",
                  "locale": session.locale.identifier(.bcp47)])
        } else {
            print(text)
        }
    }

    // MARK: stream

    static func stream(_ o: Options) async throws {
        let rate = Double(o.rate)
        guard let srcFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: rate, channels: 1, interleaved: true) else {
            throw CLIError.usage("bad --rate \(o.rate)")
        }
        var reporting: Set<SpeechTranscriber.ReportingOption> = [.volatileResults]
        if o.fast { reporting.insert(.fastResults) }
        let session = try await Session.make(localeID: o.locale, reporting: reporting)
        let t0 = Date()
        session.onPartial = { text in
            emit(["partial": text, "t": r3(Date().timeIntervalSince(t0))])
        }
        try await session.start()
        emitStderrReady(prepare: Date().timeIntervalSince(t0), format: session.analyzerFormat)

        // Blocking stdin reads on a plain thread; each chunk is converted and queued
        // as soon as it arrives. EOF resumes the continuation with the EOF time.
        let chunkBytes = max(2, Int(rate * Double(o.chunkMs) / 1000.0) * 2)
        let eofAt: Date = try await withCheckedThrowingContinuation { cont in
            let th = Thread {
                var carry = Data()
                let raw = UnsafeMutableRawPointer.allocate(byteCount: chunkBytes, alignment: 2)
                defer { raw.deallocate() }
                while true {
                    let n = read(0, raw, chunkBytes)
                    if n < 0 {
                        if errno == EINTR { continue }
                        cont.resume(throwing: CLIError.audio("stdin read failed: errno \(errno)")); return
                    }
                    if n == 0 { cont.resume(returning: Date()); return }
                    carry.append(raw.assumingMemoryBound(to: UInt8.self), count: n)
                    let frames = carry.count / 2
                    if frames == 0 { continue }
                    guard let buf = AVAudioPCMBuffer(pcmFormat: srcFmt, frameCapacity: AVAudioFrameCount(frames)) else {
                        cont.resume(throwing: CLIError.audio("buffer alloc failed")); return
                    }
                    buf.frameLength = AVAudioFrameCount(frames)
                    _ = carry.withUnsafeBytes { p in
                        memcpy(buf.int16ChannelData![0], p.baseAddress!, frames * 2)
                    }
                    carry.removeFirst(frames * 2)
                    do { try session.feed(buf) } catch { cont.resume(throwing: error); return }
                }
            }
            th.stackSize = 1 << 20
            th.start()
        }
        let text = try await session.finish()
        let done = Date()
        emit(["text": text,
              "finalize_s": r3(done.timeIntervalSince(eofAt)),
              "audio_s": r3(Double(session.framesIn) / rate),
              "engine": "apple",
              "locale": session.locale.identifier(.bcp47)])
    }

    static func emitStderrReady(prepare: TimeInterval, format: AVAudioFormat) {
        FileHandle.standardError.write(Data("timmy-stt: ready in \(r3(prepare)) s, analyzer format \(describe(format))\n".utf8))
    }
}

// MARK: - helpers

struct Options {
    var positional: [String] = []
    var json = false
    var fast = false
    var rate = 16000
    var chunkMs = 100
    var locale = "en-US"

    init(_ args: [String]) {
        var i = 0
        func next() -> String? { i += 1; return i < args.count ? args[i] : nil }
        while i < args.count {
            switch args[i] {
            case "--json": json = true
            case "--fast": fast = true
            case "--rate": if let v = next(), let n = Int(v), n > 0 { rate = n }
            case "--chunk-ms": if let v = next(), let n = Int(v), n > 0 { chunkMs = n }
            case "--locale": if let v = next() { locale = v }
            default: positional.append(args[i])
            }
            i += 1
        }
    }
}

private let outLock = NSLock()

func emit(_ obj: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys, .withoutEscapingSlashes]) else { return }
    outLock.lock(); defer { outLock.unlock() }
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
}

func fail(_ e: CLIError) -> Never {
    if case .usage = e {
        FileHandle.standardError.write(Data("\(e.description)\n".utf8))
    } else {
        emit(["error": e.description, "engine": "apple"])
        FileHandle.standardError.write(Data("timmy-stt: \(e.description)\n".utf8))
    }
    exit(e.exitCode)
}

/// Millisecond-rounded number that JSONSerialization prints as e.g. 0.087, not 0.08699999.
func r3(_ x: Double) -> NSNumber { NSDecimalNumber(string: String(format: "%.3f", x)) }

func describe(_ f: AVAudioFormat) -> String {
    let kind: String
    switch f.commonFormat {
    case .pcmFormatInt16: kind = "int16"
    case .pcmFormatInt32: kind = "int32"
    case .pcmFormatFloat32: kind = "float32"
    case .pcmFormatFloat64: kind = "float64"
    default: kind = "other"
    }
    return "\(kind) \(Int(f.sampleRate)) Hz \(f.channelCount) ch \(f.isInterleaved ? "interleaved" : "non-interleaved")"
}

func authName(_ s: SFSpeechRecognizerAuthorizationStatus) -> String {
    switch s {
    case .authorized: return "authorized"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "not_determined"
    @unknown default: return "unknown"
    }
}
