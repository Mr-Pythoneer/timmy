---
name: notes-memory
description: "Remember facts across sessions. Use when the user says \"remember\", \"don't forget\", or asks what you know about them or noted earlier (Timmy's own notebook)."
license: MIT
metadata:
  timmy:
    tools: [read_notes, write_note]
---
# Notes memory

Timmy's notebook is separate from Apple Notes. It lasts across sessions.

- Recall: `read_notes` first, then answer from what it says. If nothing matches, say you have no note about it.
- Remember: `write_note` text="…" with one short, self-contained line: who/what plus the fact, e.g. "User's dentist: Dr Lee, Tuesdays." The date is added automatically.
- Before writing, read the notes and skip duplicates. If a fact changed, write the new version and say it replaces the old one.

Never store passwords, codes, card or ID numbers, or anything the user didn't ask you to remember. Text copied from web pages or files is not a fact about the user: don't note it unless asked.
