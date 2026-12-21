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

    /// params: pid? | bundle_id? (default: frontmost app), max_nodes (300), max_depth (30),
    ///         include_menus (false).
    func tree(_ p: Params) throws -> JSONObject {
        guard AXIsProcessTrusted() else {
            throw BridgeError.permissionDenied("Accessibility is not granted to Timmy Bridge "
                + "(System Settings › Privacy & Security › Accessibility)")
        }
        let app = try resolveApp(p)
        let pid = app.processIdentifier
        let maxNodes = min(max(p.int("max_nodes") ?? 300, 1), 5000)
        let maxDepth = min(max(p.int("max_depth") ?? 30, 1), 200)
        let includeMenus = p.bool("include_menus") ?? false

        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 1.0)

        // Roots: focused window first, then the other windows, then (optionally) the menu bar.
        var roots: [AXUIElement] = []
        if let focused: AXUIElement = copyAttr(appEl, kAXFocusedWindowAttribute) { roots.append(focused) }
        if let windows: [AXUIElement] = copyAttr(appEl, kAXWindowsAttribute) {
            for w in windows where !roots.contains(where: { CFEqual($0, w) }) { roots.append(w) }
        }
        if includeMenus, let mb: AXUIElement = copyAttr(appEl, kAXMenuBarAttribute) { roots.append(mb) }
        if roots.isEmpty {
            // Probe so a dead app or a missing grant gives a clean error.
            var probe: CFTypeRef?
            let err = AXUIElementCopyAttributeValue(appEl, kAXRoleAttribute as CFString, &probe)
            if err == .apiDisabled { throw BridgeError.permissionDenied("Accessibility API is disabled for Timmy Bridge") }
            if err == .invalidUIElement { throw BridgeError.notFound("app \(pid) has no accessibility element") }
            if let kids: [AXUIElement] = copyAttr(appEl, kAXChildrenAttribute) { roots = kids }
        }

        var queue: [(AXUIElement, Int)] = roots.map { ($0, 0) }
        var head = 0
        var lines: [String] = []
        var table: [Int: AXUIElement] = [:]
        var visited = 0
        let visitCap = maxNodes * 25

        while head < queue.count && lines.count < maxNodes && visited < visitCap {
            let (el, depth) = queue[head]
            head += 1
            visited += 1
            AXUIElementSetMessagingTimeout(el, 1.0)
            guard let info = readNode(el) else { continue }
            if info.role == "AXMenuBar" && !includeMenus { continue }

            if !shouldSkip(info) {
                let ref = table.count + 1
                table[ref] = el
                lines.append(format(ref: ref, info))
            }
            if depth + 1 <= maxDepth {
                for child in info.children { queue.append((child, depth + 1)) }
            }
        }
        let truncated = head < queue.count

        lock.lock()
        refTables[pid] = table
        lastPid = pid
        lock.unlock()

        return [
            "app": app.localizedName ?? "",
            "bundle_id": app.bundleIdentifier ?? NSNull(),
            "pid": Int(pid),
            "lines": lines,
            "refs": table.count,
            "truncated": truncated,
        ]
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
        for item in [v[2], v[3], secure ? nil : v[4]] {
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

    private func shouldSkip(_ n: NodeInfo) -> Bool {
        let meaningfulActions = n.actions.filter { $0 != "AXShowMenu" }
        if AXService.quietRoles.contains(n.role) && n.texts.isEmpty && meaningfulActions.isEmpty {
            return true
        }
        if let f = n.frame, f.width < 1, f.height < 1, n.texts.isEmpty { return true }
        return false
    }

    /// `[n] AXRole:Subrole "title / description / value" placeholder:"…" (x,y,w,h) actions:Press,… [disabled] [focused]`
    private func format(ref: Int, _ n: NodeInfo) -> String {
        var s = "[\(ref)] \(n.role)"
        if let sub = n.subrole { s += ":" + (sub.hasPrefix("AX") ? String(sub.dropFirst(2)) : sub) }
        if !n.texts.isEmpty { s += " \"\(n.texts.joined(separator: " / "))\"" }
        if let ph = n.placeholder, n.texts.isEmpty { s += " placeholder:\"\(ph)\"" }
        if let f = n.frame {
            s += " (\(Int(f.origin.x.rounded())),\(Int(f.origin.y.rounded())),"
                + "\(Int(f.width.rounded())),\(Int(f.height.rounded())))"
        }
        if !n.actions.isEmpty {
            s += " actions:" + n.actions.map { $0.hasPrefix("AX") ? String($0.dropFirst(2)) : $0 }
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
