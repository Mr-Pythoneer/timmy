---
name: shortcuts
description: "Run Apple Shortcuts by name. Use when the user names a shortcut or asks for something one of their shortcuts does."
license: MIT
metadata:
  timmy:
    tools: [shortcuts_run, run_shell]
---
# Shortcuts

1. List them first (read-only): `run_shell` command=`shortcuts list`. Use the exact name from that list.
2. Run: `shortcuts_run` name="Exact Name", optionally input="text".
3. Its output comes back as text. Report it, and say if it was empty.

Shortcuts the user has allowlisted run straight away. Others ask the user first. Anything whose name sounds like it sends, posts or messages always asks and needs a click: that's expected, don't try to get round it.

If no shortcut matches, say which ones are close; don't create or edit shortcuts (that needs the Shortcuts app and the user).
`shortcuts list --folder-name "Name"` lists one folder; `shortcuts list --show-identifiers` adds ids.
