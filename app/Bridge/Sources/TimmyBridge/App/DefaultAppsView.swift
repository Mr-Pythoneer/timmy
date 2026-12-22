import AppKit
import TimmyLogic
import UniformTypeIdentifiers

/// Settings → Default apps: which app Timmy uses for what, and names that stand for an app or a link.
/// Every change is saved at once; the core reads the file again for the next request.
final class DefaultAppsView: NSObject, NSTextFieldDelegate {
    /// A test copy with its own core socket gets its own file.
    static let path = AppPaths.coreSocketOverridden
        ? (AppPaths.coreSocket as NSString).deletingLastPathComponent + "/defaults.json" : Paths.timmy + "/defaults.json"
    static let ledgerID = "io.github.mrpythoneer.ledger"

    private(set) var settings = DefaultApps()
    let view = NSStackView()
    var onResize: (() -> Void)?

    private let calendar = NSPopUpButton(), claude = NSPopUpButton(), links = NSPopUpButton()
    private let calendarNote = makeLabel("Timmy reads what Ledger shows: your classes, homework and calendars. In Ledger's settings, "
        + "the Ledger calendar under For Other Apps must be on.", size: 11, color: .secondaryLabelColor)
    private var jobs: [(job: DefaultApps.Job, popup: NSPopUpButton)] = []
    private let nameRows = NSStackView()
    private var rows: [(name: NSTextField, target: NSTextField, note: NSTextField, view: NSView)] = []
    private let addButton = NSButton(title: "Add a name", target: nil, action: nil)

    override init() {
        super.init()
        view.orientation = .vertical
        view.alignment = .leading
        view.spacing = 8
        nameRows.orientation = .vertical
        nameRows.alignment = .leading
        nameRows.spacing = 6

        for (p, a) in [(calendar, #selector(calendarChanged)), (claude, #selector(claudeChanged)), (links, #selector(linksChanged))] {
            p.target = self
            p.action = a
        }
        for j in DefaultApps.jobs {
            let p = NSPopUpButton()
            p.target = self
            p.action = #selector(jobChanged(_:))
            jobs.append((j, p))
        }
        addButton.target = self
        addButton.action = #selector(addName)
        let otherNote = makeLabel("Apps other than the Mac's own work through their buttons and menus. That is slower, and it goes wrong more often.",
                                  size: 11, color: .secondaryLabelColor)
        let namesNote = makeLabel("Say “open” and the name. It can mean an app, like Steam, or a link, like https://example.com.",
                                  size: 11, color: .secondaryLabelColor)
        for l in [calendarNote, otherNote, namesNote] { l.preferredMaxLayoutWidth = 460 }

        let all: [NSView] = [sectionTitle("Use for"), row("Calendar", calendar), calendarNote, row("“Tell Claude …”", claude), row("Links", links)]
            + jobs.map { row($0.job.title, $0.popup) } + [otherNote, sectionTitle("Your own names"), namesNote, nameRows, addButton]
        for v in all { view.addArrangedSubview(v) }
        reload()
    }

    private func row(_ title: String, _ popup: NSPopUpButton) -> NSView {
        let l = makeLabel(title, size: 13, wraps: false)
        l.widthAnchor.constraint(equalToConstant: 120).isActive = true
        popup.widthAnchor.constraint(equalToConstant: 260).isActive = true
        popup.setAccessibilityLabel(title)
        return hstack([l, popup])
    }

    // MARK: Showing

    func reload() {
        settings = DefaultApps(json: FileManager.default.contents(atPath: Self.path))
        let ws = NSWorkspace.shared
        fill(calendar, ["Apple Calendar"] + (settings.ledger || ws.urlForApplication(withBundleIdentifier: Self.ledgerID) != nil ? ["Ledger"] : []),
             select: settings.ledger ? "Ledger" : "Apple Calendar")
        fill(claude, DefaultApps.claudePlaces.map { "Claude app, \($0.title)" },
             select: "Claude app, " + (DefaultApps.claudePlaces.first { $0.key == settings.claude }?.title ?? "Chat"))
        let web = URL(string: "https://example.com")!
        let usual = ws.urlForApplication(toOpen: web).map(Self.name) ?? "none"
        let browsers = Set(ws.urlsForApplications(toOpen: web).map(Self.name)).sorted()
        fill(links, ["The Mac's default (\(usual))"] + browsers + (settings.links.isEmpty || browsers.contains(settings.links) ? [] : [settings.links]),
             select: settings.links.isEmpty ? "The Mac's default (\(usual))" : settings.links)
        for (j, p) in jobs {
            var apps = [j.own] + j.others.compactMap { ws.urlForApplication(withBundleIdentifier: $0).map(Self.name) }
            if let mine = settings.apps[j.key], !apps.contains(mine) { apps.append(mine) }
            fill(p, apps, select: settings.apps[j.key] ?? j.own)
            p.menu?.addItem(.separator())
            p.addItem(withTitle: "Other app…")
        }
        calendarNote.isHidden = !settings.ledger
        for r in rows { r.view.removeFromSuperview() }
        rows = []
        for n in settings.names { addRow(n) }
    }

    private func fill(_ p: NSPopUpButton, _ titles: [String], select: String) {
        p.removeAllItems()
        p.addItems(withTitles: titles)
        p.selectItem(withTitle: select)
    }

    static func name(_ app: URL) -> String { app.deletingPathExtension().lastPathComponent }

    static func isApp(_ name: String) -> Bool {
        ["/Applications", NSHomeDirectory() + "/Applications", "/System/Applications", "/System/Applications/Utilities", "/Applications/Utilities"]
            .contains { FileManager.default.fileExists(atPath: "\($0)/\(name).app") }
            || (name.caseInsensitiveCompare("Safari") == .orderedSame) || name.caseInsensitiveCompare("Finder") == .orderedSame
    }

    // MARK: Changing

    private func save() {
        do {
            try settings.json.write(to: URL(fileURLWithPath: Self.path), options: .atomic)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: Self.path)
            alog("settings: default apps saved (\(settings.apps.count) apps, \(settings.names.count) names)")
        } catch { alog("settings: default apps not saved: \(error.localizedDescription)") }
    }

    @objc private func calendarChanged() {
        settings.ledger = calendar.titleOfSelectedItem == "Ledger"
        calendarNote.isHidden = !settings.ledger
        save()
        onResize?()
    }

    @objc private func claudeChanged() {
        settings.claude = DefaultApps.claudePlaces[max(0, claude.indexOfSelectedItem)].key
        save()
    }

    @objc private func linksChanged() {
        settings.links = links.indexOfSelectedItem <= 0 ? "" : links.titleOfSelectedItem ?? ""
        save()
    }

    @objc private func jobChanged(_ sender: NSPopUpButton) {
        guard let (j, p) = jobs.first(where: { $0.popup === sender }) else { return }
        if p.indexOfSelectedItem == p.numberOfItems - 1 {
            guard let app = pickApp() else { p.selectItem(withTitle: settings.apps[j.key] ?? j.own); return }
            if p.item(withTitle: app) == nil { p.insertItem(withTitle: app, at: p.numberOfItems - 2) }
            p.selectItem(withTitle: app)
        }
        let app = p.titleOfSelectedItem ?? j.own
        settings.apps[j.key] = app == j.own ? nil : app
        save()
    }

    private func pickApp() -> String? {
        let p = NSOpenPanel()
        p.allowedContentTypes = [.application]
        p.directoryURL = URL(fileURLWithPath: "/Applications")
        p.prompt = "Use this app"
        return p.runModal() == .OK ? p.url.map(Self.name) : nil
    }

    // MARK: Names

    private func addRow(_ n: DefaultApps.Name) {
        let name = NSTextField(string: n.name), target = NSTextField(string: n.target)
        name.placeholderString = "homework site"
        target.placeholderString = "app or link"
        name.setAccessibilityLabel("Name")
        target.setAccessibilityLabel("App or link it means")
        name.widthAnchor.constraint(equalToConstant: 150).isActive = true
        target.widthAnchor.constraint(equalToConstant: 260).isActive = true
        target.lineBreakMode = .byTruncatingTail
        target.cell?.isScrollable = true
        name.delegate = self
        target.delegate = self
        let remove = NSButton(image: NSImage(systemSymbolName: "minus.circle", accessibilityDescription: "Remove this name")!,
                              target: self, action: #selector(removeName(_:)))
        remove.isBordered = false
        let note = makeLabel("", size: 11, color: .systemOrange)
        note.preferredMaxLayoutWidth = 440
        note.isHidden = true
        let v = vstack([hstack([name, target, remove]), note], spacing: 2)
        nameRows.addArrangedSubview(v)
        rows.append((name, target, note, v))
    }

    @objc func addName() {
        guard rows.count < DefaultApps.maxNames else { return }
        addRow(.init(name: "", target: ""))
        onResize?()
        view.window?.makeFirstResponder(rows.last?.name)
    }

    @objc private func removeName(_ sender: NSButton) {
        guard let i = rows.firstIndex(where: { sender.isDescendant(of: $0.view) }) else { return }
        rows[i].view.removeFromSuperview()
        rows.remove(at: i)
        saveNames()
        onResize?()
    }

    func controlTextDidEndEditing(_ note: Notification) { saveNames() }

    /// Automated check: change things the way clicks do, and look at what lands in the file.
    func selfTest() {
        func check(_ what: String, _ ok: Bool) { alog("selftest: \(ok ? "PASS" : "FAIL") settings: \(what)") }
        func file() -> DefaultApps { DefaultApps(json: FileManager.default.contents(atPath: Self.path)) }
        guard AppPaths.coreSocketOverridden else { return }
        let before = file()
        check("the file is shown", before.ledger && calendar.titleOfSelectedItem == "Ledger" && rows.count == before.names.count)
        calendar.selectItem(withTitle: "Apple Calendar")
        calendarChanged()
        check("another calendar is saved", !file().ledger && calendarNote.isHidden)
        claude.selectItem(at: 1)
        claudeChanged()
        check("another place for Claude is saved", file().claude == "code")
        if let (j, p) = jobs.first {
            p.selectItem(withTitle: j.own)
            jobChanged(p)
            check("back to the Mac's own app", file().apps[j.key] == nil)
        }
        addName()
        rows.last?.name.stringValue = "Broken"
        rows.last?.target.stringValue = "No Such App 123"
        saveNames()
        check("an unknown app is explained, not saved", rows.last?.note.isHidden == false && file().names == before.names)
        rows.last?.target.stringValue = "example.org/a"
        saveNames()
        check("a fixed name is saved", rows.last?.note.isHidden == true && file().names.contains(.init(name: "broken", target: "https://example.org/a")))
        if let b = rows.last?.view.subviews.first?.subviews.compactMap({ $0 as? NSButton }).last { removeName(b) }
        check("a removed name is gone", file().names == before.names)
        let mode = (try? FileManager.default.attributesOfItem(atPath: Self.path)[.posixPermissions] as? Int) ?? 0
        check("only you can read the file", mode == 0o600)
    }

    /// Also called when the window closes, so a name isn't lost because its field still had the cursor.
    func saveNames() {
        var resize = false
        for r in rows {
            let started = !r.name.stringValue.isEmpty && !r.target.stringValue.isEmpty
            let problem = started ? DefaultApps.problem(.init(name: r.name.stringValue, target: r.target.stringValue), isApp: Self.isApp) : nil
            resize = resize || r.note.isHidden != (problem == nil)
            r.note.stringValue = problem ?? ""
            r.note.isHidden = problem == nil
        }
        let before = settings.json
        settings.names = rows.map { .init(name: $0.name.stringValue, target: $0.target.stringValue) }
            .filter { DefaultApps.problem($0, isApp: Self.isApp) == nil }
        if settings.json != before { save() }
        if resize { onResize?() }
    }
}
