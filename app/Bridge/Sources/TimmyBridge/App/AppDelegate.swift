import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var server: SocketServer?
    private var idleTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []
    private var controller: AppController?

    /// Timmy.app is the always-running hotkey listener, so it never quits on its
    /// own. Only an explicit `-idleQuitSeconds N` (testing) brings back the old
    /// bridge behaviour of quitting after N s with no bridge client.
    private var idleQuitSeconds: TimeInterval? {
        let v = UserDefaults.standard.double(forKey: "idleQuitSeconds")
        return v > 0 ? v : nil
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if DebugFlags.isolated {
            let path = UserDefaults.standard.string(forKey: "debugLog") ?? NSTemporaryDirectory() + "timmy-test.log"
            Log.shared.open(path: path)
            appLogger.open(path: path)
            alog("isolated test copy pid=\(getpid())")
            _ = ProcessInfo.processInfo.beginActivity(options: .userInitiated, reason: "timing tests")   // no App Nap while transparent
            installSignalHandlers()
            let c = AppController()
            controller = c
            c.start()
            return
        }
        Log.shared.open(path: Paths.logFile)
        appLogger.open(path: AppPaths.appLog)
        let idle = idleQuitSeconds.map { "\(Int($0))s" } ?? "off"
        log("launch pid=\(getpid()) version=\(BridgeInfo.version) bundle=\(BridgeInfo.bundleID) idle_quit=\(idle)")
        alog("launch pid=\(getpid()) version=\(BridgeInfo.version) path=\(Bundle.main.bundlePath)")

        // One Timmy at a time: the old "Timmy Bridge" has the same bundle id and the same socket.
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: BridgeInfo.bundleID)
            .filter { $0.processIdentifier != getpid() }
        if let other = others.first {
            alog("another Timmy is already running (pid \(other.processIdentifier), \(other.bundleURL?.path ?? "?")); quitting")
            log("another instance is running (pid \(other.processIdentifier)); quitting")
            NSApp.terminate(nil)
            return
        }

        installSignalHandlers()

        let router = Router()
        let server = SocketServer(path: Paths.socket, router: router)
        do {
            try server.start()
            self.server = server
            router.server = server
        } catch {
            // The menu-bar side still works; only the core's privileged calls are missing.
            log("ERROR could not start socket server: \(error)")
            alog("bridge socket server failed: \(error)")
        }

        if let secs = idleQuitSeconds, self.server != nil {
            idleTimer = Timer.scheduledTimer(withTimeInterval: min(30, max(1, secs / 4)), repeats: true) { [weak self] _ in
                self?.checkIdle(secs)
            }
        }

        let c = AppController()
        controller = c
        c.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        controller?.shutdown()
        server?.stop()
        log("exit")
        alog("exit")
    }

    private func checkIdle(_ secs: TimeInterval) {
        guard let server else { return }
        let (active, lastSeen) = server.clientState()
        if active == 0, Date().timeIntervalSince(lastSeen) > secs {
            log("no client for \(Int(secs))s, quitting (-idleQuitSeconds)")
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
