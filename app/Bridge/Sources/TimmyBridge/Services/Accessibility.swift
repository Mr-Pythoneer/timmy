import AppKit
import ApplicationServices

/// ax_tree / ax_act. Refs are small integers that index a per-pid table; the
/// table is replaced by every ax_tree for that pid, so refs are valid until the
/// next ax_tree of the same app.
final class AXService: @unchecked Sendable {
    private let lock = NSLock()
    private var refTables: [pid_t: [Int: AXUIElement]] = [:]
    private var lastPid: pid_t?

    /// Containers that are only worth a line if they carry text or actions.
    private static let quietRoles: Set<String> = [
        "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea", "AXLayoutItem", "AXUnknown",
        "AXSplitter", "AXRuler", "AXMatte", "AXGrowArea",
    ]
    /// Actions that every element has and that only add noise.
    private static let noiseActions: Set<String> = [
        "AXScrollToVisible", "AXShowAlternateUI", "AXShowDefaultUI",
    ]
    private static let valueRoles: Set<String> = [
        "AXTextField", "AXTextArea", "AXComboBox", "AXSlider", "AXSearchField",
    ]
    private static let attrs: [String] = [
        kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
        kAXValueAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute,
        kAXFocusedAttribute, kAXChildrenAttribute, "AXPlaceholderValue",
    ]

    // MARK: ax_tree

    /// Default depth limits when the caller gives no max_depth. Web content (below an
    /// AXWebArea) nests far deeper than native UI: every <div> is a level.
    private static let nativeMaxDepth = 30
    private static let webMaxDepth = 150

    /// params: pid? | bundle_id? (default: frontmost app), max_nodes (300),
    ///         max_depth (default 30 for native UI, 150 inside web content), include_menus (false).
    func tree(_ p: Params) throws -> JSONObject {
        guard AXIsProcessTrusted() else {
            throw BridgeError.permissionDenied("Accessibility is not granted to Timmy Bridge "
                + "(System Settings › Privacy & Security › Accessibility)")
        }
        let app = try resolveApp(p)
        let pid = app.processIdentifier
        let maxNodes = min(max(p.int("max_nodes") ?? 300, 1), 5000)
        let explicitDepth = p.int("max_depth").map { min(max($0, 1), 400) }
        let includeMenus = p.bool("include_menus") ?? false

        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 1.0)

        // Electron/Chromium build their accessibility tree only when asked to.
        let (kind, newlyEnabled) = enableWebAccessibility(app, appEl)

        var walk = try walkTree(appEl, pid: pid, maxNodes: maxNodes, explicitDepth: explicitDepth,
                                includeMenus: includeMenus)
        if newlyEnabled && kind != .native && walk.roots > 0 {
            // Chromium fills its tree in asynchronously after the switch; give it up to 4 s.
            for _ in 0..<8 where !walk.sawWebArea {
                usleep(500_000)
                walk = try walkTree(appEl, pid: pid, maxNodes: maxNodes, explicitDepth: explicitDepth,
                                    includeMenus: includeMenus)
            }
        }

        lock.lock()
        refTables[pid] = walk.table
        lastPid = pid
        lock.unlock()

        return [
            "app": app.localizedName ?? "",
            "bundle_id": app.bundleIdentifier ?? NSNull(),
            "pid": Int(pid),
            "lines": walk.lines,
            "refs": walk.table.count,
            "truncated": walk.truncated,
            "web": walk.sawWebArea,
            "app_kind": kind.rawValue,
        ]
    }

    private struct Walk {
        var lines: [String] = []
        var table: [Int: AXUIElement] = [:]
        var truncated = false
        var sawWebArea = false
        var roots = 0            // windows found (menu bar not counted)
    }

    private func walkTree(_ appEl: AXUIElement, pid: pid_t, maxNodes: Int, explicitDepth: Int?,
                          includeMenus: Bool) throws -> Walk {
        // Roots: focused window first, then the other windows, then (optionally) the menu bar.
        var roots: [AXUIElement] = []
        if let focused: AXUIElement = copyAttr(appEl, kAXFocusedWindowAttribute) { roots.append(focused) }
        if let windows: [AXUIElement] = copyAttr(appEl, kAXWindowsAttribute) {
            for w in windows where !roots.contains(where: { CFEqual($0, w) }) { roots.append(w) }
        }
        let windowCount = roots.count
        if includeMenus, let mb: AXUIElement = copyAttr(appEl, kAXMenuBarAttribute) { roots.append(mb) }
        if roots.isEmpty {
            // Probe so a dead app or a missing grant gives a clean error.
            var probe: CFTypeRef?
            let err = AXUIElementCopyAttributeValue(appEl, kAXRoleAttribute as CFString, &probe)
            if err == .apiDisabled { throw BridgeError.permissionDenied("Accessibility API is disabled for Timmy Bridge") }
            if err == .invalidUIElement { throw BridgeError.notFound("app \(pid) has no accessibility element") }
            if let kids: [AXUIElement] = copyAttr(appEl, kAXChildrenAttribute) { roots = kids }
        }

        // Breadth-first, so a node cap still shows every window's top-level structure.
        var queue: [(el: AXUIElement, depth: Int, web: Bool)] = roots.map { ($0, 0, false) }
        var head = 0
        var w = Walk()
        w.roots = windowCount
        var visited = 0
        let visitCap = maxNodes * 25

        while head < queue.count && w.lines.count < maxNodes && visited < visitCap {
            let (el, depth0, web0) = queue[head]
            head += 1
            visited += 1
            AXUIElementSetMessagingTimeout(el, 1.0)
            guard var info = readNode(el) else { continue }
            if info.role == "AXMenuBar" && !includeMenus { continue }
            var depth = depth0
            let web = web0 || info.role == "AXWebArea"
            if info.role == "AXWebArea" { w.sawWebArea = true }

            // Collapse single-child chains: walk through lone empty containers, and fold a
            // lone text child into the line of a control or heading that shows it anyway.
            let emitted = !shouldSkip(info, web: web)
            while info.children.count == 1 && visited < visitCap {
                let only = info.children[0]
                AXUIElementSetMessagingTimeout(only, 1.0)
                guard let c = readNode(only) else { break }
                if c.role == "AXWebArea" { break }   // keep the page root visible
                if shouldSkip(c, web: web) {
                    visited += 1
                    depth += 1
                    info.children = c.children
                    continue
                }
                if emitted && info.role != "AXWindow" && c.role == "AXStaticText" && c.children.isEmpty
                    && c.actions.allSatisfy({ $0 == "AXShowMenu" || $0 == "AXPress" }) {
                    visited += 1
                    for t in c.texts where !info.texts.contains(t) { info.texts.append(t) }
                    info.children = []
                }
                break
            }

            if emitted {
                let ref = w.table.count + 1
                w.table[ref] = el
                w.lines.append(format(ref: ref, info, web: web))
            }
            let limit = explicitDepth ?? (web ? AXService.webMaxDepth : AXService.nativeMaxDepth)
            if depth + 1 <= limit {
                for child in info.children { queue.append((child, depth + 1, web)) }
            } else if !info.children.isEmpty {
                w.truncated = true
            }
        }
        if head < queue.count { w.truncated = true }
        return w
    }

    // MARK: web content (Electron / Chromium)

    enum AppKind: String { case native, electron, chromium }

    /// pid -> which attributes we switched on. Never reset: switching them back off
    /// would throw away the tree the app just built (and VoiceOver users may rely on it).
    private var webEnabled: [pid_t: String] = [:]

    private static let chromiumBundles: Set<String> = [
        "com.google.Chrome", "com.google.Chrome.beta", "com.google.Chrome.dev", "com.google.Chrome.canary",
        "org.chromium.Chromium", "com.microsoft.edgemac", "com.brave.Browser", "com.vivaldi.Vivaldi",
        "com.operasoftware.Opera", "company.thebrowser.Browser", "company.thebrowser.dia",
    ]

    static func kind(of app: NSRunningApplication) -> AppKind {
        if let bid = app.bundleIdentifier, chromiumBundles.contains(bid) { return .chromium }
        guard let url = app.bundleURL?.appendingPathComponent("Contents/Frameworks"),
              let names = try? FileManager.default.contentsOfDirectory(atPath: url.path) else { return .native }
        if names.contains("Electron Framework.framework") { return .electron }
        for n in names where n.hasSuffix(".framework")
            && (n.contains("Chromium") || n.hasSuffix(" Framework.framework") && (n.contains("Chrome")
                || n.contains("Edge") || n.contains("Browser"))) {
            return .chromium
        }
        return .native
    }

    /// Sets AXManualAccessibility (all apps; Electron's documented switch) and, for
    /// Chromium browsers/CEF apps, AXEnhancedUserInterface (what VoiceOver sets).
    /// Returns the app kind and whether this call switched it on for the first time.
    private func enableWebAccessibility(_ app: NSRunningApplication, _ appEl: AXUIElement) -> (AppKind, Bool) {
        let pid = app.processIdentifier
        let kind = AXService.kind(of: app)
        lock.lock()
        let done = webEnabled[pid] != nil
        lock.unlock()
        if done { return (kind, false) }

        var set: [String] = []
        // Electron returns attributeUnsupported here even when it works, so ignore the result.
        let e1 = AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        set.append("AXManualAccessibility=\(e1.rawValue)")
        if kind == .chromium {
            let e2 = AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
            set.append("AXEnhancedUserInterface=\(e2.rawValue)")
        }
        lock.lock()
        webEnabled[pid] = set.joined(separator: ",")
        // Forget pids of apps that have quit, so a reused pid is treated as new.
        if webEnabled.count > 64 {
            webEnabled = webEnabled.filter { NSRunningApplication(processIdentifier: $0.key) != nil }
        }
        lock.unlock()
        log("ax_tree: web accessibility on for \(app.localizedName ?? "?") (pid \(pid), \(kind.rawValue)): "
            + set.joined(separator: " "))
        return (kind, true)
    }

    // MARK: ax_act

    /// params: ref, action (press|set_value|focus|show_menu|raise|confirm|cancel|increment|decrement
    ///         or a raw "AX…" action name), value? (for set_value), pid? (default: pid of the last ax_tree).
    func act(_ p: Params) throws -> JSONObject {
        guard AXIsProcessTrusted() else {
            throw BridgeError.permissionDenied("Accessibility is not granted to Timmy Bridge")
        }
        let ref = try p.requireInt("ref")
        let action = try p.requireString("action")

        lock.lock()
        let pid: pid_t? = p.int("pid").map { pid_t($0) } ?? lastPid
        let el = pid.flatMap { refTables[$0]?[ref] }
        lock.unlock()
        guard let pid, let el else {
            throw BridgeError.badRef("ref \(ref) is not in the latest ax_tree"
                + (pid.map { " for pid \($0)" } ?? "") + "; call ax_tree again")
        }
        AXUIElementSetMessagingTimeout(el, 2.0)

        switch action {
        case "press", "AXPress":
            try check(AXUIElementPerformAction(el, kAXPressAction as CFString), action, ref)
        case "set_value":
            guard p.has("value") else { throw BridgeError.badRequest("set_value needs 'value'") }
            let value: CFTypeRef
            if let s = p.string("value") { value = s as CFString }
            else if let n = p.raw["value"] as? NSNumber { value = n }
            else { throw BridgeError.badRequest("value must be a string or number") }
            try check(AXUIElementSetAttributeValue(el, kAXValueAttribute as CFString, value), action, ref)
        case "focus":
            let role: String? = copyAttr(el, kAXRoleAttribute)
            if role == "AXWindow" {
                try check(AXUIElementPerformAction(el, kAXRaiseAction as CFString), action, ref)
                _ = AXUIElementSetAttributeValue(el, kAXMainAttribute as CFString, kCFBooleanTrue)
            } else {
                try check(AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue),
                          action, ref)
            }
            onMain { _ = NSRunningApplication(processIdentifier: pid)?.activate() }
        case "show_menu":
            try check(AXUIElementPerformAction(el, kAXShowMenuAction as CFString), action, ref)
        default:
            let mapped: String = [
                "raise": kAXRaiseAction, "confirm": kAXConfirmAction, "cancel": kAXCancelAction,
                "increment": kAXIncrementAction, "decrement": kAXDecrementAction, "pick": kAXPickAction,
            ][action] ?? action
            guard mapped.hasPrefix("AX") else {
                throw BridgeError.badRequest("unknown action '\(action)'; use press, set_value, focus, "
                    + "show_menu, raise, confirm, cancel, increment, decrement, or an AX action name")
            }
            try check(AXUIElementPerformAction(el, mapped as CFString), action, ref)
        }
        return ["done": true, "ref": ref, "action": action, "pid": Int(pid)]
    }

    private func check(_ err: AXError, _ action: String, _ ref: Int) throws {
        switch err {
        case .success: return
        case .invalidUIElement:
            throw BridgeError.badRef("ref \(ref) no longer exists (the UI changed); call ax_tree again")
        case .actionUnsupported, .attributeUnsupported, .illegalArgument:
            throw BridgeError.badRequest("element \(ref) does not support '\(action)'")
        case .apiDisabled, .notImplemented:
            throw BridgeError.permissionDenied("Accessibility is not available for this element")
        case .cannotComplete:
            throw BridgeError.internalError("the app did not respond to '\(action)' in time")
        default:
            throw BridgeError.internalError("'\(action)' failed with AXError \(err.rawValue)")
        }
    }

    // MARK: helpers

    private func resolveApp(_ p: Params) throws -> NSRunningApplication {
        if let pid = p.int("pid") {
            guard let app = NSRunningApplication(processIdentifier: pid_t(pid)) else {
                throw BridgeError.notFound("no running app with pid \(pid)")
            }
            return app
        }
        if let bid = p.string("bundle_id") {
            guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: bid).first else {
                throw BridgeError.notFound("no running app with bundle id \(bid)")
            }
            return app
        }
        guard let app = onMain({ NSWorkspace.shared.frontmostApplication }) else {
            throw BridgeError.notFound("no frontmost app")
        }
        return app
    }

    private struct NodeInfo {
        var role = ""
        var subrole: String?
        var level: Int?          // AXHeading: its value is the heading level, not text
        var texts: [String] = []
        var placeholder: String?
        var frame: CGRect?
        var enabled = true
        var focused = false
        var actions: [String] = []
        var children: [AXUIElement] = []
    }

    private func readNode(_ el: AXUIElement) -> NodeInfo? {
        var raw: CFArray?
        let err = AXUIElementCopyMultipleAttributeValues(
            el, AXService.attrs as CFArray, AXCopyMultipleAttributeOptions(rawValue: 0), &raw)
        guard err == .success, let values = raw as? [AnyObject], values.count == AXService.attrs.count else {
            return nil
        }
        let v = values.map(unwrap)
        guard let role = v[0] as? String else { return nil }

        var info = NodeInfo()
        info.role = role
        info.subrole = (v[1] as? String).flatMap { $0.isEmpty || $0 == "AXUnknown" ? nil : $0 }
        let secure = info.subrole == "AXSecureTextField"
        var seen = Set<String>()
        var value: AnyObject? = secure ? nil : v[4]
        if role == "AXHeading", let n = value as? NSNumber {
            info.level = n.intValue
            value = nil
        }
        for item in [v[2], v[3], value] {
            guard let s = stringify(item) else { continue }
            if seen.insert(s).inserted { info.texts.append(s) }
        }
        info.placeholder = stringify(v[10])
        if let pos = v[5], let size = v[6] {
            var pt = CGPoint.zero
            var sz = CGSize.zero
            if CFGetTypeID(pos) == AXValueGetTypeID(), CFGetTypeID(size) == AXValueGetTypeID(),
               AXValueGetValue(pos as! AXValue, .cgPoint, &pt), AXValueGetValue(size as! AXValue, .cgSize, &sz) {
                info.frame = CGRect(origin: pt, size: sz)
            }
        }
        info.enabled = (v[7] as? Bool) ?? true
        info.focused = (v[8] as? Bool) ?? false
        info.children = (v[9] as? [AXUIElement]) ?? []

        var names: CFArray?
        if AXUIElementCopyActionNames(el, &names) == .success, let list = names as? [String] {
            info.actions = list.filter { !AXService.noiseActions.contains($0) && !$0.contains(":") }
        }
        if AXService.valueRoles.contains(role) || AXService.valueRoles.contains(info.subrole ?? "") {
            var settable = DarwinBoolean(false)
            if AXUIElementIsAttributeSettable(el, kAXValueAttribute as CFString, &settable) == .success,
               settable.boolValue {
                info.actions.append("SetValue")
            }
        }
        return info
    }

    /// Chromium gives every web node Press and ShowMenu, so in web content they say
    /// nothing about what is clickable except on these roles.
    private static let webControlRoles: Set<String> = [
        "AXButton", "AXLink", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton",
        "AXMenuItem", "AXTab", "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXSlider",
        "AXDisclosureTriangle", "AXSwitch", "AXToggle", "AXIncrementor", "AXColorWell", "AXDateField",
    ]

    private func shownActions(_ n: NodeInfo, web: Bool) -> [String] {
        guard web else { return n.actions }
        if AXService.webControlRoles.contains(n.role) { return n.actions.filter { $0 != "AXShowMenu" } }
        return n.actions.filter { $0 == "SetValue" }
    }

    private func shouldSkip(_ n: NodeInfo, web: Bool = false) -> Bool {
        let meaningfulActions = shownActions(n, web: web).filter { $0 != "AXShowMenu" }
        if web && n.texts.isEmpty && meaningfulActions.isEmpty
            && (n.role == "AXGroup" || n.role == "AXStaticText" || n.role == "AXGeneric") {
            return true
        }
        if web, let f = n.frame, f.width < 1 || f.height < 1, n.texts.isEmpty { return true }
        if AXService.quietRoles.contains(n.role) && n.texts.isEmpty && meaningfulActions.isEmpty {
            return true
        }
        // Unlabelled decorative images (very common in web content) say nothing to a text reader.
        if n.role == "AXImage" && n.texts.isEmpty && meaningfulActions.isEmpty { return true }
        if let f = n.frame, f.width < 1, f.height < 1, n.texts.isEmpty { return true }
        return false
    }

    /// `[n] AXRole:Subrole "title / description / value" placeholder:"…" (x,y,w,h) actions:Press,… [disabled] [focused]`
    private func format(ref: Int, _ n: NodeInfo, web: Bool = false) -> String {
        var s = "[\(ref)] \(n.role)"
        if let sub = n.subrole { s += ":" + (sub.hasPrefix("AX") ? String(sub.dropFirst(2)) : sub) }
        if let level = n.level { s += ":h\(level)" }
        if !n.texts.isEmpty { s += " \"\(n.texts.joined(separator: " / "))\"" }
        if let ph = n.placeholder, n.texts.isEmpty { s += " placeholder:\"\(ph)\"" }
        if let f = n.frame {
            s += " (\(Int(f.origin.x.rounded())),\(Int(f.origin.y.rounded())),"
                + "\(Int(f.width.rounded())),\(Int(f.height.rounded())))"
        }
        let actions = shownActions(n, web: web)
        if !actions.isEmpty {
            s += " actions:" + actions.map { $0.hasPrefix("AX") ? String($0.dropFirst(2)) : $0 }
                .joined(separator: ",")
        }
        if !n.enabled { s += " disabled" }
        if n.focused { s += " focused" }
        return s
    }

    private func unwrap(_ v: AnyObject) -> AnyObject? {
        if CFGetTypeID(v) == AXValueGetTypeID(), AXValueGetType(v as! AXValue) == .axError { return nil }
        if v is NSNull { return nil }
        return v
    }

    private func stringify(_ v: AnyObject?) -> String? {
        guard let v else { return nil }
        var s: String
        if let str = v as? String {
            s = str
        } else if let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID() {
            s = n.stringValue
        } else if let url = v as? URL {
            s = url.absoluteString
        } else {
            return nil
        }
        s = s.replacingOccurrences(of: "\"", with: "'")
            .components(separatedBy: .whitespacesAndNewlines).filter { !$0.isEmpty }.joined(separator: " ")
        if s.isEmpty { return nil }
        if s.count > 80 { s = String(s.prefix(79)) + "…" }
        return s
    }

    private func copyAttr<T>(_ el: AXUIElement, _ attr: String) -> T? {
        var v: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, attr as CFString, &v) == .success, let v else { return nil }
        return v as? T
    }
}
