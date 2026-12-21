---
name: app-control
description: "Operate any Mac app by its UI. Use for \"in <app>, do …\", clicking through an app's menus or buttons, or when an app drawer's recipes aren't enough."
license: MIT
metadata:
  timmy:
    tools: [open_app, applescript, ui_tree, ui_act, input_key, input_type, window_manage]
---
# Any app

Try these in order; stop at the first that works.

1. **Its drawer.** Every installed app has one: activate_skill name="app-<name>" (e.g. app-microsoft-excel), or find_tools "<app>". It lists the app's AppleScript commands, links and command line.
2. **AppleScript** if the app has a dictionary: `tell application "X" to …`. Unknown commands (only if it ships a dictionary file): run_shell `sdef "/Applications/X.app" | grep -o 'command name="[^"]*"' | head -40`.
3. **Command line or link** if the drawer lists one (`open "scheme://…"`, `code file`, `soffice --headless …`).
4. **The UI.** open_app, then ui_tree app="X" (refs for buttons, fields, menus) → ui_act press/set_value/show_menu. Menu item: ui_act show_menu on the menu-bar item, ui_tree again, press the item. Keyboard: input_key "cmd+…" with the app in front (window_manage focus first).
5. **Vision** when ui_tree is nearly empty (games, canvases, some Electron apps): look question="where is the … button?" mode=point, then input_click at those points.

After each change, check it (ui_tree or look). Anything that sends, posts, buys, installs, deletes or changes settings asks the user. Password managers, the firewall and exam apps are open/quit only: that's enforced.
