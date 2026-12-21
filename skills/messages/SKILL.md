---
name: messages
description: "Text someone with Messages. Use for \"text mom…\", \"message Sam that…\", \"tell Alex I'm late\": finds the number in Contacts, then sends (iMessage/SMS); sending always asks the user first."
license: MIT
metadata:
  timmy:
    tools: [applescript]
---
# Messages

1) Find the number in Contacts (read-only):
```
set q to "Mom"
set out to {}
tell application "Contacts"
  repeat with p in (every person whose name contains q or nickname contains q)
    repeat with ph in phones of p
      set end of out to (name of p) & " | " & (value of ph)
    end repeat
  end repeat
  try
    repeat with r in (related names of my card)
      if (label of r) contains q or (q is "Mom" and (label of r) contains "Mother") or (q is "Dad" and (label of r) contains "Father") then set end of out to "related: " & (value of r)
    end repeat
  end try
end tell
set AppleScript's text item delimiters to linefeed
return out as text
```
"related: X" → search again for X. None or several → ask the user (needs_user). Never guess a number.

2) Send (the user is always asked first; expected):
```
tell application "Messages"
  set svc to 1st account whose service type = iMessage
  send "I'll be 12 min late" to participant "+15551234567" of svc
end tell
```
If iMessage fails, the same with `service type = SMS`.

Write the message the way the user would, short, first person, no emoji unless they used one. If the user said no, don't send it another way (no clipboard tricks): stop and say so.
