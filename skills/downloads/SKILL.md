---
name: downloads
description: "Download files, tidy Downloads. Use for \"download this\", \"where did my download go\", or cleaning up and sorting the Downloads folder."
license: MIT
metadata:
  timmy:
    tools: [browser_download, fs_list, fs_move, fs_trash, run_shell]
---
# Downloads

Downloading:
- `browser_download` ref_or_url=<link ref from the snapshot, or a URL>. The user always confirms first. The file lands in the workspace downloads folder; report its path and size.
- Only download what the user asked for, from the site they meant. Never run or open a downloaded installer or script.

Finding recent downloads (read-only):
- `fs_list` path="~/Downloads"
- newest first: `run_shell` command=`ls -lt ~/Downloads | head -15`
- where a file came from: `mdls -name kMDItemWhereFroms ~/Downloads/<file>`

Tidying ~/Downloads (asks the user, since it's outside the workspace):
1. List first and tell the user the plan (e.g. PDFs to Documents/PDFs, images to Pictures/Downloads, old .dmg files to the Trash).
2. `fs_move` src dst for each group; dst ending in "/" means "into this folder".
3. `fs_trash` for removals, never `rm`: the Trash can be undone.
4. List again and report what moved where.
