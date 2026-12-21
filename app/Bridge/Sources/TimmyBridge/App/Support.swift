import Foundation

enum BridgeInfo {
    static let bundleID = Bundle.main.bundleIdentifier ?? "io.github.mrpythoneer.timmy"
    static let version = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "dev"
    static let launchedAt = Date()
}

enum Paths {
    static let home = FileManager.default.homeDirectoryForCurrentUser.path
    static let timmy = home + "/.timmy"
    static let run = timmy + "/run"
    static let socket = run + "/bridge.sock"
    static let shots = run + "/shots"
    static let logs = timmy + "/logs"
    static let logFile = logs + "/bridge.log"

    /// mkdir -p with mode 0700 on the leaf (and fix the mode if it already exists).
    static func ensurePrivateDir(_ path: String) throws {
        try FileManager.default.createDirectory(
            atPath: path, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        chmod(path, 0o700)
    }

    static func expand(_ path: String) -> String {
        (path as NSString).expandingTildeInPath
    }
}

/// Append-only log at ~/.timmy/logs/bridge.log (rotated to .1 at 5 MB on launch).
final class Log {
    static let shared = Log()
    private let lock = NSLock()
    private var handle: FileHandle?
    private let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    func open(path: String) {
        lock.lock(); defer { lock.unlock() }
        let dir = (path as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        if let attrs = try? FileManager.default.attributesOfItem(atPath: path),
           let size = attrs[.size] as? Int, size > 5_000_000 {
            try? FileManager.default.removeItem(atPath: path + ".1")
            try? FileManager.default.moveItem(atPath: path, toPath: path + ".1")
        }
        if !FileManager.default.fileExists(atPath: path) {
            FileManager.default.createFile(atPath: path, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        handle = FileHandle(forWritingAtPath: path)
        handle?.seekToEndOfFile()
    }

    func write(_ message: String) {
        lock.lock(); defer { lock.unlock() }
        let line = "\(formatter.string(from: Date())) \(message)\n"
        if let handle, let data = line.data(using: .utf8) {
            handle.write(data)
        } else {
            FileHandle.standardError.write(line.data(using: .utf8)!)
        }
    }
}

func log(_ message: String) { Log.shared.write(message) }

/// Run async work from a blocking request thread (request handlers run on GCD
/// worker threads, never on the main thread, so blocking here is fine).
final class ResultBox<T>: @unchecked Sendable { var result: Result<T, Error>? }

func runBlocking<T>(_ op: @escaping () async throws -> T) throws -> T {
    let sem = DispatchSemaphore(value: 0)
    let box = ResultBox<T>()
    Task.detached {
        do { box.result = .success(try await op()) } catch { box.result = .failure(error) }
        sem.signal()
    }
    sem.wait()
    return try box.result!.get()
}

/// Read something from the main thread (AppKit state such as the frontmost app).
func onMain<T>(_ body: () -> T) -> T {
    if Thread.isMainThread { return body() }
    return DispatchQueue.main.sync(execute: body)
}
