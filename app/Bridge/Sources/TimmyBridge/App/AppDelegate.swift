import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var server: SocketServer?
    private var idleTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []

    /// Quit after this long with no client connected. Override for testing with
    /// `open -g -a "Timmy Bridge.app" --args -idleQuitSeconds 60`.
    private var idleQuitSeconds: TimeInterval {
        let v = UserDefaults.standard.double(forKey: "idleQuitSeconds")
        return v > 0 ? v : 30 * 60
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Log.shared.open(path: Paths.logFile)
        log("launch pid=\(getpid()) version=\(BridgeInfo.version) bundle=\(BridgeInfo.bundleID) "
            + "idle_quit=\(Int(idleQuitSeconds))s")

        let router = Router()
        let server = SocketServer(path: Paths.socket, router: router)
        do {
            try server.start()
        } catch {
            log("FATAL could not start socket server: \(error)")
            NSApp.terminate(nil)
            return
        }
        self.server = server
        router.server = server

        idleTimer = Timer.scheduledTimer(withTimeInterval: min(30, max(1, idleQuitSeconds / 4)), repeats: true) { [weak self] _ in
            self?.checkIdle()
        }
        installSignalHandlers()
    }

    func applicationWillTerminate(_ notification: Notification) {
        server?.stop()
        log("exit")
    }

    private func checkIdle() {
        guard let server else { return }
        let (active, lastSeen) = server.clientState()
        if active == 0, Date().timeIntervalSince(lastSeen) > idleQuitSeconds {
            log("no client for \(Int(idleQuitSeconds))s, quitting (the core relaunches on demand)")
            NSApp.terminate(nil)
        }
    }

    /// `kill <pid>` should still clean up the socket.
    private func installSignalHandlers() {
        for sig in [SIGTERM, SIGINT, SIGHUP] {
            signal(sig, SIG_IGN)
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            src.setEventHandler {
                log("signal \(sig), quitting")
                NSApp.terminate(nil)
            }
            src.resume()
            signalSources.append(src)
        }
    }
}
