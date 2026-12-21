import Foundation

/// One accepted client. Writes and close happen under one lock so a slow
/// handler can never write into a closed (and possibly reused) descriptor.
final class Connection: @unchecked Sendable {
    let fd: Int32
    let serial: Int
    private let lock = NSLock()
    private var closed = false

    init(fd: Int32, serial: Int) { self.fd = fd; self.serial = serial }

    func send(_ data: Data) {
        lock.lock(); defer { lock.unlock() }
        guard !closed else { return }
        data.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
            var off = 0
            while off < buf.count {
                let n = Darwin.write(fd, buf.baseAddress! + off, buf.count - off)
                if n > 0 { off += n; continue }
                if n < 0 && errno == EINTR { continue }
                return  // peer gone; the read loop will notice and close
            }
        }
    }

    func close() {
        lock.lock(); defer { lock.unlock() }
        guard !closed else { return }
        closed = true
        Darwin.close(fd)
    }
}

/// Newline-delimited JSON over ~/.timmy/run/bridge.sock. One thread per client
/// reads lines; each request runs on a concurrent queue, so one client can have
/// several requests in flight and replies are matched by "id".
final class SocketServer: @unchecked Sendable {
    let path: String
    let router: Router
    private var listenFD: Int32 = -1
    private let stateLock = NSLock()
    private var active = 0
    private var lastSeen = Date()
    private var serialCounter = 0
    private let workQueue = DispatchQueue(label: "bridge.requests", qos: .userInitiated, attributes: .concurrent)

    static let maxLineBytes = 32 * 1024 * 1024

    init(path: String, router: Router) {
        self.path = path
        self.router = router
    }

    func clientState() -> (active: Int, lastSeen: Date) {
        stateLock.lock(); defer { stateLock.unlock() }
        return (active, lastSeen)
    }

    func start() throws {
        let dir = (path as NSString).deletingLastPathComponent
        try Paths.ensurePrivateDir(dir)
        try removeStaleSocket()

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw posixError("socket") }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8)
        let capacity = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count < capacity else {
            Darwin.close(fd)
            throw BridgeError.internalError("socket path too long: \(path)")
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            raw.copyBytes(from: pathBytes)
            raw[pathBytes.count] = 0
        }
        addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)

        let bound = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0 else { Darwin.close(fd); throw posixError("bind \(path)") }
        chmod(path, 0o600)
        guard listen(fd, 16) == 0 else { Darwin.close(fd); throw posixError("listen") }
        listenFD = fd
        log("listening on \(path)")

        let t = Thread { [weak self] in self?.acceptLoop() }
        t.name = "bridge.accept"
        t.start()
    }

    func stop() {
        if listenFD >= 0 {
            Darwin.close(listenFD)
            listenFD = -1
            unlink(path)
        }
    }

    /// A leftover socket from a crashed run is removed. If something answers on
    /// it, another bridge is alive and we refuse to steal its socket.
    private func removeStaleSocket() throws {
        var st = stat()
        guard lstat(path, &st) == 0 else { return }
        guard (st.st_mode & S_IFMT) == S_IFSOCK else {
            throw BridgeError.internalError("\(path) exists and is not a socket")
        }
        if canConnect() {
            throw BridgeError.internalError("another bridge is already serving \(path)")
        }
        unlink(path)
        log("removed stale socket")
    }

    private func canConnect() -> Bool {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            raw.copyBytes(from: bytes)
            raw[bytes.count] = 0
        }
        let r = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        return r == 0
    }

    private func acceptLoop() {
        while true {
            let fd = listenFD
            guard fd >= 0 else { return }
            let c = accept(fd, nil, nil)
            if c < 0 {
                if errno == EINTR || errno == ECONNABORTED { continue }
                if listenFD >= 0 { log("accept stopped: \(String(cString: strerror(errno)))") }
                return
            }
            var uid: uid_t = 0
            var gid: gid_t = 0
            if getpeereid(c, &uid, &gid) != 0 || uid != getuid() {
                log("rejected client with uid \(uid) (we are \(getuid()))")
                Darwin.close(c)
                continue
            }
            var one: Int32 = 1
            setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))

            stateLock.lock()
            serialCounter += 1
            active += 1
            lastSeen = Date()
            let conn = Connection(fd: c, serial: serialCounter)
            stateLock.unlock()

            let t = Thread { [weak self] in self?.serve(conn) }
            t.name = "bridge.client.\(conn.serial)"
            t.start()
        }
    }

    private func serve(_ conn: Connection) {
        log("client \(conn.serial) connected")
        defer {
            conn.close()
            stateLock.lock()
            active -= 1
            lastSeen = Date()
            stateLock.unlock()
            log("client \(conn.serial) disconnected")
        }
        var buffer = Data()
        var chunk = [UInt8](repeating: 0, count: 64 * 1024)
        while true {
            let n = chunk.withUnsafeMutableBytes { Darwin.read(conn.fd, $0.baseAddress, $0.count) }
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { return }
            buffer.append(chunk, count: n)
            while let nl = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: buffer.startIndex..<nl)
                buffer.removeSubrange(buffer.startIndex...nl)
                if line.isEmpty { continue }
                workQueue.async { [router] in
                    conn.send(router.handleLine(line))
                }
            }
            if buffer.count > SocketServer.maxLineBytes {
                conn.send(Wire.error(id: NSNull(), .badRequest("request line too long")))
                return
            }
        }
    }

    private func posixError(_ what: String) -> BridgeError {
        BridgeError.internalError("\(what): \(String(cString: strerror(errno)))")
    }
}
