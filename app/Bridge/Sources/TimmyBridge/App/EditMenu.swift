import AppKit

/// The standard Edit menu. A menu-bar app shows no menus, but AppKit still routes ⌘V, ⌘C, ⌘X, ⌘A and ⌘Z
/// through NSApp.mainMenu: without one, those keys do nothing in Timmy's text fields.
/// No ⌘Q or ⌘W on purpose: the panels take keys while another app is in front, and those keys are meant for it.
func makeEditMenu() -> NSMenu {
    let edit = NSMenu(title: "Edit")
    edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
    edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
    edit.addItem(.separator())
    edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
    edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
    edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
    edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

    let main = NSMenu()
    main.addItem(NSMenuItem(title: "Timmy", action: nil, keyEquivalent: ""))   // the first slot is the app menu
    main.items[0].submenu = NSMenu(title: "Timmy")
    let item = NSMenuItem(title: "Edit", action: nil, keyEquivalent: "")
    item.submenu = edit
    main.addItem(item)
    return main
}
