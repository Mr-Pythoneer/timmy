// voicekit-probe: drive VoiceKit without a microphone.
//
//   voicekit-probe file <audio> [--partials] [--lead-in S]      one JSON line
//   voicekit-probe bench [--clips DIR] [--out JSON] [--limit N] [--lead-in S[,S...]]   one pass per lead-in
//   voicekit-probe mic-status                       read-only AVCaptureDevice status (never opens the mic)
//
// Nothing here ever uses AudioSource.microphone.
import AVFoundation
import Foundation
import VoiceKit

setvbuf(stdout, nil, _IOLBF, 0)

func emit(_ obj: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
}

func die(_ msg: String, code: Int32 = 2) -> Never {
    FileHandle.standardError.write(("voicekit-probe: " + msg + "\n").data(using: .utf8)!)
    exit(code)
}

func r3(_ x: Double?) -> Any { x.map { ($0 * 1000).rounded() / 1000 } ?? NSNull() }

func reasonName(_ r: VoiceResult.Reason) -> String {
    switch r {
    case .endpoint: return "endpoint"
    case .maxLength: return "maxLength"
    case .finished: return "finished"
    case .cancelled: return "cancelled"
    case .error(let s): return "error: " + s
    }
}

@available(macOS 26.0, *)
struct Run {
    var result: VoiceResult
    var diag: VoiceCapture.Diagnostics
    var partials: [(Double, String)]
}

@available(macOS 26.0, *)
func runFile(_ url: URL, capture: VoiceCapture, done: @escaping (Run) -> Void) {
    var partials: [(Double, String)] = []
    let t0 = ProcessInfo.processInfo.systemUptime
    capture.onPartial = { partials.append((ProcessInfo.processInfo.systemUptime - t0, $0)) }
    capture.onLevel = nil
    capture.onEnd = { r in done(Run(result: r, diag: capture.lastDiagnostics ?? .init(), partials: partials)) }
    do {
        try capture.start(source: .file(url))
    } catch {
        done(Run(result: VoiceResult(text: "", reason: .error("\(error)"), audioSeconds: 0, finalizeSeconds: 0),
                 diag: .init(), partials: []))
    }
}

@available(macOS 26.0, *)
func record(_ run: Run) -> [String: Any] {
    let d = run.diag
    var endAfter: Double? = nil
    var endpointDelay: Double? = nil
    if let se = d.sourceEnd {
        if let del = d.delivered { endAfter = del - se }
        if let ce = d.captureEnd { endpointDelay = ce - se }
    }
    return [
        "text": run.result.text,
        "reason": reasonName(run.result.reason),
        "audio_s": r3(run.result.audioSeconds),
        "finalize_s": r3(run.result.finalizeSeconds),
        "end_after_last_sample_s": r3(endAfter),
        "endpoint_delay_s": r3(endpointDelay),
        "file_s": r3(d.fileSeconds),
        "capture_end_s": r3(d.captureEnd),
        "speech_start_s": r3(d.speechStart),
        "analyzer_ready_s": r3(d.analyzerReady),
        "partials": d.partials,
        "first_partial_s": r3(d.firstPartial),
    ]
}

func loadavg() -> [Double] {
    var l = [Double](repeating: 0, count: 3)
    _ = getloadavg(&l, 3)
    return l.map { ($0 * 100).rounded() / 100 }
}

func pct(_ xs: [Double], _ p: Double) -> Double {
    let s = xs.sorted()
    guard !s.isEmpty else { return .nan }
    let k = Double(s.count - 1) * p
    let lo = Int(k.rounded(.down)), hi = Int(k.rounded(.up))
    return s[lo] + (s[hi] - s[lo]) * (k - Double(lo))
}

func stats(_ xs: [Double]) -> [String: Any] {
    guard !xs.isEmpty else { return [:] }
    return ["median": r3(pct(xs, 0.5)), "p90": r3(pct(xs, 0.9)), "max": r3(xs.max()), "min": r3(xs.min()),
            "mean": r3(xs.reduce(0, +) / Double(xs.count))]
}

let args = Array(CommandLine.arguments.dropFirst())
func opt(_ name: String) -> String? {
    guard let i = args.firstIndex(of: name), i + 1 < args.count else { return nil }
    return args[i + 1]
}

guard let cmd = args.first else {
    die("usage: voicekit-probe file <audio> [--partials] | bench [--clips DIR] [--out JSON] [--limit N] | mic-status")
}

if cmd == "mic-status" {
    let s = MicPermission.status()
    let names: [AVAuthorizationStatus: String] = [.notDetermined: "notDetermined", .denied: "denied",
                                                   .restricted: "restricted", .authorized: "authorized"]
    emit(["mic_status": names[s] ?? "unknown"])
    exit(0)
}

if #available(macOS 26.0, *) { probeMain(cmd) } else { die("needs macOS 26", code: 3) }

func leadIns(_ def: String) -> [Double] {
    (opt("--lead-in") ?? def).split(separator: ",").compactMap { Double($0) }
}

@available(macOS 26.0, *)
func makeCapture(lead: Double) -> VoiceCapture {
    var c = VoiceCapture.Config()
    c.fileLeadInSeconds = lead
    return VoiceCapture(config: c)
}

@available(macOS 26.0, *)
func probeMain(_ cmd: String) -> Never {
    switch cmd {
    case "file":
        guard args.count >= 2 else { die("file <audio>") }
        let url = URL(fileURLWithPath: (args[1] as NSString).expandingTildeInPath)
        let capture = makeCapture(lead: leadIns("0").first ?? 0)
        runFile(url, capture: capture) { run in
            var o = record(run)
            o["lead_in_s"] = capture.config.fileLeadInSeconds
            if args.contains("--partials") { o["partial_texts"] = run.partials.map { ["t": r3($0.0), "text": $0.1] } }
            emit(o)
            exit(run.result.reason == .endpoint || run.result.reason == .finished ? 0 : 1)
        }
        dispatchMain()

    case "bench":
        let clipsDir = URL(fileURLWithPath: ((opt("--clips") ?? "~/timmy-sandbox/voice-clips") as NSString).expandingTildeInPath)
        let outPath = opt("--out")
        let limit = Int(opt("--limit") ?? "") ?? Int.max
        guard let data = try? Data(contentsOf: clipsDir.appendingPathComponent("clips.json")),
              let clips = (try? JSONSerialization.jsonObject(with: data)) as? [[String: Any]] else {
            die("no clips.json in \(clipsDir.path) (eval/voice/make_clips.sh makes them)")
        }
        let todo = Array(clips.prefix(limit))
        let leads = leadIns("0.5,0")
        var passes: [[String: Any]] = []
        let tBench = Date()

        func runPass(_ p: Int) {
            if p == leads.count { finishBench(); return }
            let capture = makeCapture(lead: leads[p])
            var rows: [[String: Any]] = []
            let tPass = Date()
            let loadBefore = loadavg()
            func next(_ i: Int) {
                if i == todo.count {
                    var sum = summarize(rows, wall: Date().timeIntervalSince(tPass))
                    sum["loadavg_1_5_15_before_after"] = [loadBefore, loadavg()]
                    passes.append(["lead_in_s": leads[p], "summary": sum, "clips": rows])
                    runPass(p + 1)
                    return
                }
                let c = todo[i]
                let file = c["file"] as! String, ref = c["text"] as! String
                runFile(clipsDir.appendingPathComponent(file), capture: capture) { run in
                    var o = record(run)
                    o["file"] = file
                    o["voice"] = c["voice"] ?? ""
                    o["ref"] = ref
                    let w = WER.wer(ref: ref, hyp: run.result.text)
                    o["wer"] = r3(w)
                    o["exact"] = w == 0
                    o["load1"] = loadavg()[0]
                    rows.append(o)
                    FileHandle.standardError.write(String(format: "[lead %.1f %2d/%d] %@ %@ wer=%.2f fin=%.3f  %@\n", leads[p], i + 1, todo.count,
                        file, o["reason"] as! String, w, run.result.finalizeSeconds, run.result.text).data(using: .utf8)!)
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { next(i + 1) }
                }
            }
            next(0)
        }

        func summarize(_ rows: [[String: Any]], wall: Double) -> [String: Any] {
            func col(_ k: String) -> [Double] { rows.compactMap { $0[k] as? Double } }
            let wers = col("wer")
            let reasons = Dictionary(grouping: rows, by: { $0["reason"] as! String }).mapValues(\.count)
            let partialCounts = rows.compactMap { $0["partials"] as? Int }.map(Double.init)
            let endpointRows = rows.filter { $0["reason"] as? String == "endpoint" }
            return [
                "clips": rows.count,
                "mean_wer": r3(wers.reduce(0, +) / Double(max(1, wers.count))),
                "exact": rows.filter { $0["exact"] as? Bool == true }.count,
                "reasons": reasons,
                "speech_detected": rows.filter { !($0["speech_start_s"] is NSNull) }.count,
                "finalize_s": stats(col("finalize_s")),
                "endpoint_delay_s_endpoint_only": stats(endpointRows.compactMap { $0["endpoint_delay_s"] as? Double }),
                "end_after_last_sample_s": stats(col("end_after_last_sample_s")),
                "analyzer_ready_s": stats(col("analyzer_ready_s")),
                "partials_per_clip": stats(partialCounts),
                "clips_with_partial_before_capture_end": rows.filter {
                    guard let fp = $0["first_partial_s"] as? Double, let ce = $0["capture_end_s"] as? Double else { return false }
                    return fp < ce
                }.count,
                "wall_s": r3(wall),
            ]
        }

        func finishBench() {
            let out: [String: Any] = [
                "what": "VoiceKit (app/VoiceKit) end to end: AudioSource.file at real-time pace (20 ms chunks), lead-in + 1.5 s of low noise (uniform ±0.002) -> 16 kHz mono -> Endpointer + SpeechAnalyzer (volatileResults) -> fixTimes. WER normalisation = app/SpeechCLI/bench/bench_apple.py (ported).",
                "date": ISO8601DateFormatter().string(from: Date()),
                "os": ProcessInfo.processInfo.operatingSystemVersionString,
                "config": ["silence_ms": 700, "max_s": 30, "pre_roll_ms": 300, "locale": "en-US", "tail_s": 1.5],
                "passes": passes,
                "wall_s": r3(Date().timeIntervalSince(tBench)),
            ]
            let json = try! JSONSerialization.data(withJSONObject: out, options: [.prettyPrinted, .sortedKeys])
            if let outPath {
                try! json.write(to: URL(fileURLWithPath: outPath))
                FileHandle.standardError.write("wrote \(outPath)\n".data(using: .utf8)!)
            }
            for p in passes { emit(["lead_in_s": p["lead_in_s"]!, "summary": p["summary"]!]) }
            exit(0)
        }

        runPass(0)
        dispatchMain()

    default:
        die("unknown command \(cmd)")
    }
}
