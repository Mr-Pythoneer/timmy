---
name: file-search
description: "Find files with Spotlight. Use when the user can't find a file or asks where something is, by name, kind (pdf, image), date or the text inside."
license: MIT
metadata:
  timmy:
    tools: [fs_search, run_shell, fs_list]
---
# File search

The user's description is fuzzy; file names are short. Strategy, in order:
1. Pick the ONE most distinctive word (drop "that", "the", course codes like IB/AP, "textbook", "file"): "IB physics textbook" → physics. Search names across the usual places:
   `mdfind -onlyin ~ -name physics 2>/dev/null | grep -v -e /Library/ -e /. | head -20`
2. Filter by kind if the user implied one (book/paper/notes → PDF/EPUB): add `| grep -i -e .pdf -e .epub`.
3. Nothing? List likely folders newest first: `ls -t ~/Downloads ~/Desktop ~/Documents | head -40`, and judge names yourself (an author or publisher can identify a textbook).
4. Still nothing: text inside files, `mdfind -onlyin ~ "exact phrase" 2>/dev/null | head -20`.

Other Spotlight queries (always `-onlyin`, `2>/dev/null`, `| head`):
- PDFs from the last 7 days: `mdfind -onlyin ~ 'kMDItemContentTypeTree == "com.adobe.pdf" && kMDItemFSContentChangeDate >= $time.today(-7)'`
- name pattern: `mdfind -onlyin ~/Documents 'kMDItemFSName == "*budget*.xlsx"c'`
- where a download came from: `mdls -name kMDItemWhereFroms <file>`

fs_search searches the workspace unless you pass root="~".
Answer with the full path and why you think it's the one (e.g. "Tsokos is the IB physics author"); if several match, list them.
