# Phase 7 report: the panel (2026-12-21)

**Acceptance:** "I can watch a browser task live, take over at a mock login/CAPTCHA page, hand back, and see it resume." Met by the user on the mock **login** page.

| Local time | What happened (app.log, audit log) |
|---|---|
| 18:16:41 | Request: sign in to the mock Fernhill account and read the points balance |
| 18:16:53 | Login page found; run paused and handed to the user |
| 18:17:07 | The user pressed Hand back (`panel: hand back`) |
| 18:17:09 | Timmy read the page by itself |
| 18:17:10 | Answer: 1,240 (correct) |

**Built:** Thinking, Browser, Chat and Log tabs; view-only live view; takeover and hand-back (D-36, D-41).
**Added on user feedback:** quit apps after a task (D-37), use memory better (D-38), work in the background (D-39, D-40), paste, draggable pop-ups (D-42).

**Tests:** app 78 pass; panel self-test 26 pass; drag self-test 12 pass. Core, last run earlier the same day: 1,736 pass (no core changes since).
**Idle, panel closed (measured before D-41 and D-42):** 0.02 s CPU per 66 s, 37-45 MB.

**Not verified or open**
- The user's run used the login page; a CAPTCHA page was not tried live.
- Dragging with a real mouse is checked by the user, not by the self-test.
- "What's on my calendar today?" still fails: the model picks the wrong skill and writes broken AppleScript.
- VoiceOver can't press Allow or Hand back (Phase 9).
