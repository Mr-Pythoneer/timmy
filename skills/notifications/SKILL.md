---
name: notifications
description: "Show a notification banner. Use when the user asks to be notified, pinged or shown a message when something finishes."
license: MIT
metadata:
  timmy:
    tools: [notify]
---
# Notifications

`notify` title="Timmy" text="Your download finished" shows a banner in the corner of the screen.

- Keep the title to a few words and the text to one short sentence.
- Notify at the end of a task the user asked to be told about, not for every step.
- A notification can't be checked after it shows; in final_answer put it in `not_verified` ("banner shown, can't confirm the user saw it").
- Timed reminders ("ping me at 5pm") are not possible here: Timmy only runs while working on a request. Suggest the reminders skill instead.
- Do Not Disturb or Focus can hide banners; mention that if the user says they saw nothing.
