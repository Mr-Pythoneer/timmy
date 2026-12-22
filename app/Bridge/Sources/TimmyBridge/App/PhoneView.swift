import AppKit
import CoreImage.CIFilterBuiltins

/// Runs `timmy-core phone serve` while phone access is on (docs/phone.md). It holds the server's standard input open:
/// the server stops when that closes, so it can't outlive Timmy, even after a crash.
final class PhoneServer {
    private let settings: AppSettings
    private var process: Process?
    private var leash: Pipe?
    private var tries = 0

    init(settings: AppSettings) { self.settings = settings }

    var running: Bool { process?.isRunning == true }

    /// Starts or stops it to match the setting.
    func sync() {
        guard !DebugFlags.isolated else { return }
        if settings.phone { tries = 0; start() } else { stop() }
    }

    private func start() {
        guard !running, let uv = CoreCLI.uvPath else { return }
        try? Paths.ensurePrivateDir(Paths.logs)
        let log = Paths.logs + "/phone.log"
        // A new file each time: it only says what went wrong lately.
        FileManager.default.createFile(atPath: log, contents: nil, attributes: [.posixPermissions: 0o600])
        guard let out = FileHandle(forWritingAtPath: log) else { return }
        let p = Process(), pipe = Pipe()
        p.executableURL = URL(fileURLWithPath: uv)
        p.arguments = ["run", "--project", settings.coreDir, "timmy-core", "phone", "serve", "--with-app"]
        p.currentDirectoryURL = URL(fileURLWithPath: settings.coreDir)
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = CoreCLI.childPath
        p.environment = env
        p.standardInput = pipe
        p.standardOutput = out
        p.standardError = out
        p.terminationHandler = { [weak self] dead in DispatchQueue.main.async { self?.ended(dead) } }
        do { try p.run() } catch { alog("phone: could not start: \(error.localizedDescription)"); return }
        try? out.close()
        process = p
        leash = pipe
        alog("phone: serving, pid=\(p.processIdentifier)")
    }

    private func ended(_ dead: Process) {
        guard dead === process else { return }
        process = nil
        leash = nil
        alog("phone: the server ended (\(dead.terminationStatus))")
        tries += 1
        guard settings.phone, tries <= 3 else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + Double(tries) * 3) { [weak self] in
            if self?.settings.phone == true { self?.start() }
        }
    }

    func stop() {
        guard process != nil else { return }
        process = nil
        try? leash?.fileHandleForWriting.close()
        leash = nil
        alog("phone: stopped")
    }
}

/// Settings → Phone: the switch, a code to pair with, and the phones that are.
final class PhoneView: NSObject {
    let view = NSStackView()
    var onResize: (() -> Void)?
    var onSwitch: (() -> Void)?

    private let settings: AppSettings
    private let box = NSButton(checkboxWithTitle: "Let my phone talk to Timmy", target: nil, action: nil)
    private let where_ = makeLabel("", size: 12, color: .secondaryLabelColor)
    private let pairButton = NSButton(title: "Pair a phone", target: nil, action: nil)
    private let code = makeLabel("", size: 28, wraps: false)
    private let codeNote = makeLabel("Point your phone's camera at the square, or type the code on Timmy's page. It works once, for five minutes.",
                                     size: 11, color: .secondaryLabelColor)
    private let square = NSImageView()
    private var codeRow = NSView()
    private let phones = NSStackView()
    private var ids: [String] = []
    private var hideCode: DispatchWorkItem?

    init(settings: AppSettings) {
        self.settings = settings
        super.init()
        view.orientation = .vertical
        view.alignment = .leading
        view.spacing = 8
        phones.orientation = .vertical
        phones.alignment = .leading
        box.target = self
        box.action = #selector(switched)
        pairButton.target = self
        pairButton.action = #selector(pair)
        code.font = .monospacedSystemFont(ofSize: 28, weight: .medium)
        code.isSelectable = true
        square.widthAnchor.constraint(equalToConstant: 150).isActive = true
        square.heightAnchor.constraint(equalToConstant: 150).isActive = true
        square.imageScaling = .scaleProportionallyUpOrDown
        square.setAccessibilityLabel("The pairing code as a picture for your phone's camera")
        codeNote.preferredMaxLayoutWidth = 280
        let note = makeLabel("A paired phone can ask Timmy anything you can, and say yes to his questions. Your Mac has to be awake, with Timmy open. "
            + "Lost the phone? Remove it here.", size: 11, color: .secondaryLabelColor)
        for l in [where_, note] { l.preferredMaxLayoutWidth = 460 }
        codeRow = hstack([square, vstack([code, codeNote], spacing: 6)])
        let how = NSButton(title: "How to set it up", target: self, action: #selector(showHow))
        for v in [box, note, where_, hstack([pairButton, how]), codeRow, sectionTitle("Paired phones"), phones] as [NSView] { view.addArrangedSubview(v) }
        codeRow.isHidden = true
        show(phones: [])
        show(address: nil)
    }

    func reload() {
        box.state = settings.phone ? .on : .off
        pairButton.isEnabled = settings.phone
        endCode()
        guard !DebugFlags.isolated else { return }
        ask(["list"]) { [weak self] d in self?.show(phones: d?["devices"] as? [[String: Any]] ?? []) }
        ask(["address"]) { [weak self] d in self?.show(address: d) }
    }

    private func ask(_ args: [String], _ done: @escaping ([String: Any]?) -> Void) {
        CoreCLI.run(["phone"] + args + ["--json"], coreDir: settings.coreDir) { status, out in
            let line = out.split(separator: "\n").last { $0.hasPrefix("{") }
            let d = line.flatMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) } as? [String: Any]
            if d == nil { alog("phone: `\(args.first ?? "")` gave no answer (exit \(status))") }
            done(d)
        }
    }

    private func show(address d: [String: Any]?) {
        let address = d?["address"] as? String ?? "http://127.0.0.1:8788"
        if d?["public"] as? Bool == true {
            where_.stringValue = "Careful: Tailscale Funnel is on, so the whole internet can open \(address). Turn it off with: tailscale funnel reset"
            where_.textColor = .systemOrange
        } else {
            where_.textColor = .secondaryLabelColor
            where_.stringValue = d?["shared"] as? Bool == true ? "On your phone, open \(address)"
                : d?["installed"] as? Bool == true ? "Tailscale is here, but it isn't passing Timmy's page on yet. It needs one command: tailscale serve --bg 8788"
                : "Only this Mac can open Timmy's page right now (\(address)). To reach it from your phone you need Tailscale, a private network "
                    + "between your own devices."
        }
        onResize?()
    }

    private func show(phones all: [[String: Any]]) {
        phones.arrangedSubviews.forEach { $0.removeFromSuperview() }
        ids = all.compactMap { $0["id"] as? String }
        if ids.isEmpty { phones.addArrangedSubview(makeLabel("None yet.", size: 12, color: .secondaryLabelColor, wraps: false)) }
        for (i, d) in all.enumerated() {
            let since = Date(timeIntervalSince1970: (d["since"] as? NSNumber)?.doubleValue ?? 0).formatted(date: .abbreviated, time: .omitted)
            let remove = NSButton(title: "Remove", target: self, action: #selector(removePhone(_:)))
            remove.tag = i
            remove.setAccessibilityLabel("Remove \(d["name"] as? String ?? "phone")")
            phones.addArrangedSubview(hstack([makeLabel("\(d["name"] as? String ?? "Phone"), since \(since)", size: 13, wraps: false), remove]))
        }
        onResize?()
    }

    func show(code c: String, address: String) {
        code.stringValue = c
        square.image = Self.picture(of: "\(address)/#\(c)")
        codeRow.isHidden = false
        onResize?()
        hideCode?.cancel()
        let hide = DispatchWorkItem { [weak self] in self?.reload() }
        hideCode = hide
        DispatchQueue.main.asyncAfter(deadline: .now() + 300, execute: hide)
    }

    func endCode() {
        hideCode?.cancel()
        codeRow.isHidden = true
        code.stringValue = ""
        square.image = nil
    }

    static func picture(of text: String) -> NSImage? {
        let f = CIFilter.qrCodeGenerator()
        f.message = Data(text.utf8)
        f.correctionLevel = "M"
        guard let small = f.outputImage else { return nil }
        let quiet = small.extent.insetBy(dx: -3, dy: -3)          // cameras need a white edge, also in dark mode
        let big = small.composited(over: CIImage(color: .white).cropped(to: quiet)).transformed(by: .init(scaleX: 10, y: 10))
        let rep = NSCIImageRep(ciImage: big), image = NSImage(size: rep.size)
        image.addRepresentation(rep)
        return image
    }

    @objc private func switched() {
        settings.phone = box.state == .on
        alog("settings: phone access \(settings.phone ? "on" : "off")")
        onSwitch?()
        reload()
        onResize?()
    }

    @objc private func showHow() { NSWorkspace.shared.open(URL(string: "https://github.com/Mr-Pythoneer/timmy/blob/main/docs/phone.md")!) }

    @objc private func pair() {
        pairButton.isEnabled = false
        ask(["pair"]) { [weak self] d in
            guard let self else { return }
            self.pairButton.isEnabled = self.settings.phone
            if let c = d?["code"] as? String, let a = d?["address"] as? String { self.show(code: c, address: a) }
        }
    }

    @objc private func removePhone(_ sender: NSButton) {
        guard ids.indices.contains(sender.tag) else { return }
        CoreCLI.run(["phone", "remove", ids[sender.tag]], coreDir: settings.coreDir) { [weak self] status, _ in
            alog("settings: phone removed, exit=\(status)")
            self?.reload()
        }
    }
}
