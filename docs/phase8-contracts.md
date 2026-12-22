# Phase 8 contracts: the result bar

Spec 11.3 and 12. The core gains events (all additive: an older app ignores them, an older core never sends them).

## 1. Streaming answers (core)

`chat_token {text}` stays as it is for the chat route. The tool route gets the same treatment:

| event | data | when |
|---|---|---|
| `answer_token` | `text`: the next piece of the final answer, decoded (no JSON escapes, never half a surrogate pair) | while the model writes `final_answer.summary`, or a plain-text answer |
| `answer_reset` | `why` | what was streamed so far is not the answer after all (the call was refused, or the text turned out to precede a tool call). Clear it. |

- Real tokens only: no added delay, no re-chunking of a finished text. If the backend can't stream, there are no `answer_token` events and the reply arrives whole.
- The joined `answer_token` texts since the last reset equal the final summary (after whitespace trimming), or a reset follows. The reply to `handle` remains the authority.
- Only `summary` is streamed, never `verified`, `not_verified`, tool arguments or `<think>` text.
- Everything else about a run is unchanged: budgets, timeouts, metering (tokens, cached tokens, timings), malformed-call retries, audit records. Tokens are not written to the audit log or any log.

## 2. Speech progress (core)

| event | data | when |
|---|---|---|
| `speech_sentence` | `text`, `index` (0-based), `audio_s`, `req` | this sentence starts to play now |

Sent between `speech_start` and `speech_end`, with the same `req` and `origin`. Not sent for a sentence that never plays (barge-in).

## 3. The bar (app)

- One pill. Idle size fits its text (status) and springs to a rounded rectangle as the answer grows; `NSGlassEffectView` on macOS 26, an opaque surface with Reduce Transparency, cross-fades instead of springs with Reduce Motion.
- Confirmations and takeovers use the same glass in the same place; while one is up the status pill steps aside.
- Tokens are shown as they arrive. A finished text that never streamed is shown at once, not typed out.
- Voice: the sentence being spoken is highlighted, and the auto-dismiss clock starts at `speech_end`.
- Auto-dismiss is proportional to length, times the user's setting; hover pauses it; click or Esc dismisses; copy and expand buttons; Markdown limited to bold, italic, lists, inline code and links.
