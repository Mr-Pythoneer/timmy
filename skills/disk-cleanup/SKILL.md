---
name: disk-cleanup
description: "Free disk space safely. Finds leftovers of uninstalled apps, caches, old installers and Xcode junk. Use for \"clean up my disk\", \"orphaned app folders\", \"free up space\", \"what's taking space\"."
license: MIT
metadata:
  timmy:
    python_tools: [tools.DiskScan]
    tools: [fs_trash]
---
# Disk cleanup

1. Call `disk_scan` (what="all"). Don't hand-roll `du` over ~/Library: protected folders block it, and disk_scan already compares against installed apps.
2. Present its list grouped: leftovers ([likely] first), then junk, biggest first, with the total. Caches and installers are safe (npm/uv/CocoaPods caches re-download when next needed); [likely] leftovers are usually safe; [maybe] needs the user to recognise them. Quote sizes exactly from the scan.
3. Always ask which to remove first (needs_user); the user can approve by group ("all the caches").
4. Remove ALL approved paths in ONE call: fs_trash paths=[...] (recoverable). It shows the user one card for the whole list (none if they chose "always allow"). Then say what moved. The space only comes back when the user empties the Trash, which Timmy never does: don't claim it as freed; give the total size moved.

Never empty the Trash, never touch ~/Library/Mobile Documents (iCloud), Photos or Mail data, and never delete an installed app's folder.
