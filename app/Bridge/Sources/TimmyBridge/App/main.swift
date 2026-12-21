import AppKit

// Menu-bar agent app: LSUIElement=1 in Info.plist hides the Dock icon and the
// app menu; the accessory policy makes sure of it even when run outside the bundle.
let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.mainMenu = makeEditMenu()   // paste, copy, select all… in the text fields
app.run()
