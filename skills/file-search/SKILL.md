---
name: file-search
description: "Find files with Spotlight. Use when the user can't find a file or asks where something is, by name, kind (pdf, image), date or the text inside."
license: MIT
metadata:
  timmy:
    tools: [fs_search, run_shell, fs_list]
---
# File search

`fs_search` searches the workspace by default (root="~" for the home folder). For more control use Spotlight with `run_shell` (read-only):

- by name: `mdfind -name "invoice" -onlyin ~`
- PDFs changed in the last 7 days: `mdfind -onlyin ~ 'kMDItemContentTypeTree == "com.adobe.pdf" && kMDItemFSContentChangeDate >= $time.today(-7)'`
- name pattern, case-insensitive: `mdfind -onlyin ~/Documents 'kMDItemFSName == "*budget*.xlsx"c'`
- text inside documents: `mdfind -onlyin ~ "quarterly forecast"`
- images: `kMDItemContentTypeTree == "public.image"`; folders: `kMDItemContentType == "public.folder"`
- where a download came from: `mdls -name kMDItemWhereFroms ~/Downloads/file.pdf`

Always add `-onlyin` and `| head -20`: an unbounded search can print thousands of lines.
Spotlight skips some places (hidden folders, excluded volumes); if it finds nothing, try `fs_search` with root set to the likely folder.
Report full paths, newest first when the user wants "the latest". Opening or moving the file is a separate step.
