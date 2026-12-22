import Foundation
import TimmyLogic

/// Client codes (docs/ipc.md): unavailable, lost (the core died while it was working), timeout, protocol; plus the core's own codes.
struct CoreError: Error, CustomStringConvertible {
    let code: String
    let message: String
    var description: String { "\(code): \(message)" }
}

/// NDJSON client for ~/.timmy/run/core.sock (protocol v1). Public API is main-thread
/// only; socket I/O runs on a private serial queue; replies and events come back on main.
/// Spawns the core on first use (contract §2) and never kills it (Quit sends `shutdown`).
final class CoreClient {
    var onEvent: ((_ name: String, _ data: JSONDict, _ req: Int?, _ origin: Int?) -> Void)?
    var onConnectionChange: ((Bool) -> Void)?
    /// The core isn't running and is being started (UI says "Starting Timmy…").
    var onSpawning: (() -> Void)?
    /// The core went away without saying goodbye (it broadcasts `shutdown` before every normal exit).
    var onCrash: (() -> Void)?

    private(set) var connected = false
    /// Our connection serial (from `ping`); the core tags our requests' events with it as `origin`.
    private(set) var conn: Int?

    private let settings: AppSettings
    private let io = DispatchQueue(label: "timmy.core.io")
    private var fd: Int32 = -1                       // io queue
    private var readSource: DispatchSourceRead?      // io queue
    private var splitter = LineSplitter()            // io queue
    private var nextID = 100
    private var pending: [Int: (Result<JSONDict, CoreError>) -> Void] = [:]
    private var timeouts: [Int: DispatchWorkItem] = [:]
    private var queued: [(Int, Data, Bool)] = []     // requests waiting for the connection (id, line, may spawn)
    private var connecting = false
    private var connectingSpawns = false
    private var spawned: Process?
    private var saidGoodbye = false
    private var closeOnConnect = false               // closed while the core was still starting
    private var closing = false                      // a core we shut down may still be unloading its models

    init(settings: AppSettings) { self.settings = settings }

    // MARK: calls

    /// Send a request, connecting (and spawning the core) first if needed. Returns the request id.
    /// `spawn: false` connects to a running core but never starts one (the panel's
    /// read-only views: looking at the Log tab shouldn't load models).
    @discardableResult
    func call(_ method: String, _ params: JSONDict? = nil, timeout: TimeInterval? = 10,
              autoConnect: Bool = true, spawn: Bool = true,
              completion: ((Result<JSONDict, CoreError>) -> Void)? = nil) -> Int {
        dispatchPrecondition(condition: .onQueue(.main))
        nextID += 1
        let id = nextID
        pending[id] = completion ?? { _ in }
        let data = CoreMessage.request(id: id, method: method, params: params)
        if let timeout {
            let w = DispatchWorkItem { [weak self] in
                self?.complete(id, .failure(CoreError(code: "timeout", message: "\(method): no reply in \(Int(timeout)) s")))
            }
            timeouts[id] = w
            DispatchQueue.main.asyncAfter(deadline: .now() + timeout, execute: w)
        }
        if connected {
            send(id, data)
        } else if autoConnect {
            queued.append((id, data, spawn))
            connect(spawn: spawn)
        } else {
            complete(id, .failure(CoreError(code: "unavailable", message: "not connected")))
        }
        return id
    }

    private func send(_ id: Int, _ data: Data) {
        io.async { [weak self] in
            guard let self else { return }
            if !self.writeAll(data) {
                DispatchQueue.main.async { self.connectionLost(reason: "write failed") }
            }
        }
    }

    private func complete(_ id: Int, _ result: Result<JSONDict, CoreError>) {
        timeouts.removeValue(forKey: id)?.cancel()
        guard let done = pending.removeValue(forKey: id) else { return }
        done(result)
    }

    // MARK: connecting

    private func connect(spawn: Bool) {
        guard !connecting else { return }
        connecting = true
        let leaving = closing
        connectingSpawns = spawn
        let coreDir = settings.coreDir
        var extra = settings.coreServeArgs
        if AppPaths.coreSocketOverridden { extra += ["--socket", AppPaths.coreSocket] }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            let result: Result<Handshake, CoreError>
            if leaving { self.waitForOldCore() }
            if spawn {
                result = self.connectOrSpawn(coreDir: coreDir, extraArgs: extra)
            } else if let h = self.tryHandshake() {
                result = .success(h)
            } else {
                result = .failure(CoreError(code: "unavailable", message: "Timmy's core isn't running"))
            }
            DispatchQueue.main.async { self.finishConnect(result) }
        }
    }

    /// Background: the core we just closed removes its socket last. A new one waits for that, so two never overlap.
    private func waitForOldCore() {
        let t0 = Date()
        while Date().timeIntervalSince(t0) < 15 {
            let running = DispatchQueue.main.sync { self.spawned?.isRunning ?? false }
            if !running && !FileManager.default.fileExists(atPath: AppPaths.coreSocket) { break }
            usleep(50_000)
        }
        DispatchQueue.main.sync { self.closing = false }
        alog("the old core was gone after \(String(format: "%.1f", Date().timeIntervalSince(t0))) s")
    }

    private struct Handshake { let fd: Int32; let conn: Int?; let splitter: LineSplitter; let early: [Data] }

    /// Background: ping the socket; if nobody answers, spawn the core and wait up to 20 s.
    private func connectOrSpawn(coreDir: String, extraArgs: [String]) -> Result<Handshake, CoreError> {
        if let h = tryHandshake() { return .success(h) }
        let alreadyStarting = DispatchQueue.main.sync { self.spawned?.isRunning ?? false }
        if !alreadyStarting {
            DispatchQueue.main.async { self.onSpawning?() }
            if let err = spawnCore(coreDir: coreDir, extraArgs: extraArgs) { return .failure(err) }
        }
        let deadline = Date().addingTimeInterval(20)
        while Date() < deadline {
            usleep(250_000)
            if let h = tryHandshake() { return .success(h) }
            let died = DispatchQueue.main.sync { self.spawned.map { !$0.isRunning } ?? false }
            if died {
                let status = DispatchQueue.main.sync { self.spawned?.terminationStatus ?? -1 }
                return .failure(CoreError(code: "unavailable", message: "the core exited during startup (status \(status)); see ~/.timmy/logs/core.log"))
            }
        }
        return .failure(CoreError(code: "unavailable", message: "the core did not answer within 20 s; see ~/.timmy/logs/core.log"))
    }

    /// Connect and ping synchronously. Events that arrive before the ping reply
    /// (a replayed open confirmation, say) are kept and delivered afterwards.
    private func tryHandshake() -> Handshake? {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        var nosig: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(AppPaths.coreSocket.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else { Darwin.close(fd); return nil }
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            raw.copyBytes(from: bytes)
            raw[bytes.count] = 0
        }
        addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard rc == 0 else { Darwin.close(fd); return nil }

        var tv = timeval(tv_sec: 3, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        guard writeAll(CoreMessage.request(id: 1, method: "ping", params: nil), fd: fd) else { Darwin.close(fd); return nil }

        var splitter = LineSplitter()
        var early: [Data] = []
        var buf = [UInt8](repeating: 0, count: 65536)
        let start = Date()
        while Date().timeIntervalSince(start) < 3 {
            let n = Darwin.read(fd, &buf, buf.count)
            if n <= 0 { break }
            guard let lines = try? splitter.append(Data(buf[0..<n])) else { break }
            for (i, line) in lines.enumerated() {
                if case .reply(let id, let ok, let result, _, _) = CoreMessage.parse(line), id == 1 {
                    guard ok, (result["protocol"] as? Int ?? 1) == 1 else { Darwin.close(fd); return nil }
                    early.append(contentsOf: lines[(i + 1)...])
                    var zero = timeval(tv_sec: 0, tv_usec: 0)
                    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &zero, socklen_t(MemoryLayout<timeval>.size))
                    return Handshake(fd: fd, conn: (result["conn"] as? NSNumber)?.intValue, splitter: splitter, early: early)
                }
                early.append(line)
            }
        }
        Darwin.close(fd)
        return nil
    }

    private func spawnCore(coreDir: String, extraArgs: [String]) -> CoreError? {
        guard let uv = CoreCLI.uvPath else {
            return CoreError(code: "unavailable", message: "uv not found (looked in /opt/homebrew/bin, ~/.local/bin, /usr/local/bin)")
        }
        guard FileManager.default.fileExists(atPath: coreDir + "/pyproject.toml") else {
            return CoreError(code: "unavailable", message: "no core at \(coreDir) (Settings › Core folder)")
        }
        try? Paths.ensurePrivateDir(Paths.logs)
        if !FileManager.default.fileExists(atPath: AppPaths.coreLog) {
            FileManager.default.createFile(atPath: AppPaths.coreLog, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        guard let logFH = FileHandle(forWritingAtPath: AppPaths.coreLog) else {
            return CoreError(code: "unavailable", message: "cannot open \(AppPaths.coreLog)")
        }
        logFH.seekToEndOfFile()

        let p = Process()
        p.executableURL = URL(fileURLWithPath: uv)
        p.arguments = ["run", "--project", coreDir, "timmy-core", "serve"] + extraArgs
        p.currentDirectoryURL = URL(fileURLWithPath: coreDir)
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = CoreCLI.childPath
        p.environment = env
        p.standardInput = FileHandle.nullDevice
        p.standardOutput = logFH
        p.standardError = logFH
        do {
            try p.run()
        } catch {
            try? logFH.close()
            return CoreError(code: "unavailable", message: "could not start the core: \(error.localizedDescription)")
        }
        try? logFH.close()  // the child has its own copy
        alog("core spawned pid=\(p.processIdentifier) \(uv) run --project \(coreDir) timmy-core serve \(extraArgs.joined(separator: " "))")
        DispatchQueue.main.sync { self.spawned = p }
        return nil
    }

    private func finishConnect(_ result: Result<Handshake, CoreError>) {
        connecting = false
        switch result {
        case .failure(let err):
            closeOnConnect = false
            if connectingSpawns { alog("core connect failed: \(err)") }
            // A look-only connect failed: requests that may start the core try again with a spawn.
            let retry = connectingSpawns ? [] : queued.filter { $0.2 }
            let failed = connectingSpawns ? queued : queued.filter { !$0.2 }
            queued = retry
            for (id, _, _) in failed { complete(id, .failure(err)) }
            if !retry.isEmpty { connect(spawn: true) }
        case .success(let h):
            connected = true
            saidGoodbye = false
            conn = h.conn
            alog("core connected conn=\(h.conn.map(String.init) ?? "?")")
            onConnectionChange?(true)
            io.async { [weak self] in self?.startReading(h) }
            for line in h.early { deliver(CoreMessage.parse(line)) }
            let waiting = queued
            queued.removeAll()
            if closeOnConnect {
                closeOnConnect = false
                if waiting.isEmpty { return closeCore() }
            }
            for (id, data, _) in waiting { send(id, data) }
        }
    }

    // MARK: I/O (io queue)

    private func startReading(_ h: Handshake) {
        fd = h.fd
        splitter = h.splitter
        let src = DispatchSource.makeReadSource(fileDescriptor: h.fd, queue: io)
        src.setEventHandler { [weak self] in self?.readAvailable() }
        src.setCancelHandler { Darwin.close(h.fd) }
        readSource = src
        src.resume()
    }

    private func readAvailable() {
        guard fd >= 0 else { return }
        var buf = [UInt8](repeating: 0, count: 65536)
        let n = Darwin.read(fd, &buf, buf.count)
        if n <= 0 {
            if n < 0 && (errno == EAGAIN || errno == EINTR) { return }
            // Stop the source now, or EOF keeps firing until main tears down.
            readSource?.cancel()
            readSource = nil
            fd = -1
            DispatchQueue.main.async { self.connectionLost(reason: n == 0 ? "core closed the connection" : "read error \(errno)") }
            return
        }
        do {
            let lines = try splitter.append(Data(buf[0..<n]))
            if !lines.isEmpty {
                // Parse here, not on main: browser_frame lines carry a few hundred kB of base64.
                let messages = lines.map(CoreMessage.parse)
                DispatchQueue.main.async { for m in messages { self.deliver(m) } }
            }
        } catch {
            DispatchQueue.main.async { self.connectionLost(reason: "line over 16 MiB") }
        }
    }

    private func writeAll(_ data: Data, fd explicitFD: Int32? = nil) -> Bool {
        let target = explicitFD ?? fd
        guard target >= 0 else { return false }
        return data.withUnsafeBytes { (buf: UnsafeRawBufferPointer) -> Bool in
            var off = 0
            while off < buf.count {
                let n = Darwin.write(target, buf.baseAddress! + off, buf.count - off)
                if n > 0 { off += n; continue }
                if n < 0 && errno == EINTR { continue }
                return false
            }
            return true
        }
    }

    // MARK: main-thread dispatch

    private func deliver(_ message: CoreMessage) {
        switch message {
        case .reply(let id, let ok, let result, let code, let message):
            guard let id else { alog("core sent an error with id null: \(code ?? "?")"); return }
            complete(id, ok ? .success(result)
                            : .failure(CoreError(code: code ?? "internal", message: message ?? "")))
        case .event(let name, let data, let req, let origin):
            if name == "shutdown" { saidGoodbye = true }
            onEvent?(name, data, req, origin)
        case .invalid(let why):
            alog("core sent an invalid line (\(why)); ignored")
        }
    }

    private func connectionLost(reason: String) {
        guard connected else { return }
        alog("core disconnected: \(reason)\(saidGoodbye ? "" : " (no goodbye: it crashed)")")
        let crashed = !saidGoodbye
        teardown(code: crashed ? "lost" : "unavailable")
        if crashed { onCrash?() }
    }

    private func teardown(code: String = "unavailable") {
        connected = false
        conn = nil
        io.sync {
            readSource?.cancel()   // closes the fd
            readSource = nil
            fd = -1
            splitter = LineSplitter()
        }
        let ids = Array(pending.keys)
        for id in ids { complete(id, .failure(CoreError(code: code, message: "connection to the core closed"))) }
        onConnectionChange?(false)
    }

    /// Close our connection so the core's own idle exit can run (contract §2).
    func disconnect(reason: String) {
        guard connected else { return }
        alog("core disconnect (\(reason))")
        teardown()
    }

    /// Timmy was closed: the core stops what it does, unloads its models and exits. Open requests end as "stopped".
    func closeCore() {
        let waiting = queued
        queued.removeAll()
        for (id, _, _) in waiting { complete(id, .failure(CoreError(code: "stopped", message: "Timmy was closed"))) }
        if connected {
            alog("shutting the core down")
            closing = true
            let data = CoreMessage.request(id: 1_000_000, method: "shutdown", params: nil)
            io.sync { _ = writeAll(data) }
            teardown(code: "stopped")
        } else if connecting {
            closeOnConnect = true
        } else if FileManager.default.fileExists(atPath: AppPaths.coreSocket) {
            // Not connected, but one may be waiting out its idle time with the models loaded.
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                guard let self, let h = self.tryHandshake() else { return }
                alog("shutting the idle core down")
                DispatchQueue.main.sync { self.closing = true }
                _ = self.writeAll(CoreMessage.request(id: 1_000_000, method: "shutdown", params: nil), fd: h.fd)
                Darwin.close(h.fd)
            }
        }
    }

    /// On Quit: ask the core to exit, without waiting for the reply.
    func shutdownIfConnected() {
        guard connected else { return }
        alog("sending shutdown to the core")
        let data = CoreMessage.request(id: 1_000_000, method: "shutdown", params: nil)
        io.sync { _ = writeAll(data) }
        teardown()
    }
}
