import AppKit

// Faceless agent app: LSUIElement=1 in Info.plist hides the Dock icon and menu
// bar; the accessory policy makes sure of it even when run outside the bundle.
let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
