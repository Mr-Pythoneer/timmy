---
name: claude
description: "Give the Claude app a message. Use for \"tell Claude …\" and \"ask Claude …\"."
license: MIT
metadata:
  timmy:
    listed: false
    python_tools: [tools.TellClaude]
---
# Claude

`tell_claude` opens the user's Claude app with the message filled in. The user sends it. Never open claude.ai in the browser for this, and never press Send yourself.

If the message needs something first (what's due, a file, the clipboard), find that out, then put the facts themselves in `text`. Otherwise use the user's exact words. Then final_answer: say it's ready and that Return sends it.
