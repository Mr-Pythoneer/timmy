# Phase 8 report: the result bar (2026-12-21)

**Acceptance:** "screen recordings or screenshots of voice and text flows." In `phase8/`: `voice-flow.mp4`, `text-flow.mp4`, a contact sheet of each, and `glass-contrast.png`.

These show the real app and the real glass, with a **scripted core** (canned events, dry-run microphone, no sound). The Mac was in use for a game and a call with memory nearly full, so no model was loaded for them. A live run by the user is still open.

| Check | Result |
|---|---|
| App unit tests | 90 pass |
| Bar self-test, normal / Reduce Motion + Reduce Transparency | 15 / 15 pass, three rounds in a row |
| Drag and placement self-test, on both connected displays (1710x1112 with notch, 1920x1080) | 14 pass |
| Panel / confirm self-tests | 26 / 4 pass |
| Core tests | 1,836 pass |
| Text contrast on real glass, 24 combinations | weakest 4.8:1 (target 4.5) |
| Cost per word shown | 1.5 ms average on the quietest run, up to 8 ms under load |
| Cost per animation frame | 1.0 ms average on the quietest run, up to 11 ms average under load |

**Real model (core only, before the merge):** Qwen3.5-4B streams its `final_answer`: 45 pieces, text complete 4.8 s before the reply because the model then writes its checks. Prompt caching unchanged (2,191 tokens either way).
**Real voice, played to nowhere:** three sentences announced in order as each began. First audio took 2.1 s under load.

**Two test faults fixed at the end.** Each failed one run: hidden copies running side by side shared one saved bar position, and a status shown for 41 ms was missed by a timer. The bar itself was right both times. Copies now keep their own positions, and statuses are recorded as they are set.

**Smoothness is not proven.** With a game running, macOS held background timers to about 100 ms (a bare test program showed the same), so frame-gap numbers from today say nothing about a quiet Mac.

**Not verified or open**
- The whole path live: microphone, model, streamed answer and voice together, on screen.
- Barge-in with the voice key while a sentence is marked.
- Over a full-screen app (placement is unit-tested; the window settings are unchanged from Phase 7).
- VoiceOver: labels and announcements are in place but not listened to. It still can't press Allow or Hand back (Phase 9).
