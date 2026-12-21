---
name: window-management
description: "Move, resize and focus windows. Use when the user wants an app in front, windows arranged side by side, or a window made bigger, smaller or moved."
license: MIT
metadata:
  timmy:
    tools: [window_manage, open_app, system_info]
---
# Window management

Tools: `window_manage` (action list, focus, move, resize), `open_app`, `system_info` (what=apps shows the front app).

Steps:
1. `window_manage` action=list to see which apps have windows and where they are (screen points, top-left is 0,0).
2. If the app isn't running, `open_app` first, then list again.
3. Focus: action=focus app="Safari".
4. Move: action=move app="Notes" x=0 y=25 (y=25 keeps it below the menu bar).
5. Resize: action=resize app="Notes" w=800 h=600.
6. List again to check the new position and size before saying it worked.

Side by side on a 1440-wide screen: left app move x=0 y=25 and resize w=720 h=875; right app move x=720 y=25, same size. Get the real screen size from the list output (or `system_info`) rather than guessing.

Full screen and Stage Manager aren't scriptable here; say so instead of trying keyboard shortcuts blind.
