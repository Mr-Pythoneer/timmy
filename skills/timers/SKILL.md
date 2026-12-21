---
name: timers
description: "Timers: start, list, cancel. Use for \"set a timer for 25 minutes\", \"how long is left on my timer\", \"cancel the timer\"."
license: MIT
metadata:
  timmy:
    python_tools: [tools.SetTimer, tools.ListTimers, tools.CancelTimer]
---
# Timers

- set_timer duration="<the user's words, e.g. 25 minutes>" → it notifies with a sound when done. Give a label ONLY if the user named the timer; never make one up.
- list_timers → time left on each.
- cancel_timer which="1" | "pasta" | "all".

One call, then final_answer: say the duration and when it ends. For "remind me to …" use the reminders drawer instead.
