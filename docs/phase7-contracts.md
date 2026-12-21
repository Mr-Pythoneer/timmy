# Phase 7 contracts: the panel (2026-12-21)

Spec §11.2, §8.3, §13 (audit, kill switch). Acceptance: **the user watches a browser task live in the panel, takes over at a mock login/CAPTCHA page, hands back, and sees it resume.**

## 1. Decisions

- **Takeover uses the real browser window, not input forwarding.** At a takeover the core shows Timmy's Chromium window, in front (Phase 3 `BrowserSession.start_takeover`). The user types into it directly. The panel's live view is **view-only**.
  - **Why:** passwords and one-time codes never pass through Timmy's processes, logs or socket (hard rule: never handle credentials). `BrowserSession.forward_input` stays unused.
- **Frames travel on `core.sock`, not a second `frames.sock`** (PLAN §4 said frames.sock). They go only to connections that subscribed.
  - Format: JPEG, base64, ≤ 1280 px, at most 5 fps (the newest frame wins).
  - **Why:** one socket, one peer-uid check, and at idle no stream runs.

## 2. Core IPC additions (additive, v1)

| Method | Params | Result |
|---|---|---|
| `frames` | `on: bool` | `{"on": bool, "browser_open": bool}`. On: this connection gets `browser_frame` events while a browser page exists. The screencast runs only while at least one connection is subscribed. |
| `browser_status` | – | `{"open": bool, "headless": bool, "url": str, "title": str, "tabs": [{"index", "url", "title", "active"}], "takeover": bool, "takeover_reason": str}` |
| `take_over` | `reason?: str` | User-initiated takeover while a browser is open: the window comes to the front, and **the agent's next browser action waits** until hand-back (or the takeover timeout, then it's cancelled). `{"taken": bool}`; false if no browser is open. |
| `takeover_done` | as before | Also ends a user-initiated takeover when no takeover question is open. |
| `audit_tail` | `n: int ≤ 500 = 200`, `kinds?: [str]` | `{"entries": [...]}`: the newest audit records of today (and yesterday if needed), newest last, already redacted. Read-only; no method writes the audit log. |

New events:

- **`browser_frame`** (subscribers only, not broadcast): `{"jpeg": "<base64>", "w", "h", "url", "seq"}`.
- **Browser events**, now forwarded to every client as session events:
  - `browser_launched` `{headless}`
  - `takeover_start` `{reason, url, simulated, by: "agent"|"user"}`
  - `takeover_end` `{url}`
  - `browser_closed`
  - `dialog` `{type, message}`
  - `page` `{url, title}` on main-frame navigation (at most 2/s)

Existing events the timeline uses: `route`, `plan`, `thinking`, `tool_call` `{id, tool, args}`, `decision` `{action, tier, rule, reason}`, `tool_result` `{id, ok, output}`, `needs_user`, `injection_flag`, `confirm` (ask and note), `final`, `error`, `chat_token`, `skill_activated`, `skill_preopened`, `escalation`, `budget`.
- A `tool_result` follows its `tool_call`; pair them by `id` when present, else by order.

## 3. The panel (app)

**Window**
- A floating, resizable, **non-activating** `NSPanel`.
- Size and position are remembered (`setFrameAutosaveName`).
- It opens on a dot click (this replaces the Phase 6 activity panel) and from a "Show details" link in the bar.
- It opens by itself on the Browser tab at `needs_user` / `takeover_request` / `takeover_start`.
- Esc or the close button hides it.

**Header**
- Current request text, elapsed time and the dot state.
- A **Stop** button (`stop`).

**Tabs**

1. **Thinking:** a live timeline of the current run (and the last run once it's done):
   - route (path, categories, reason);
   - plan;
   - each tool call: name, short args, result summary, duration, tier badge from the `decision`, ok/fail;
   - injection flags in amber;
   - confirmations and their answers;
   - takeover start/end;
   - final (verified / not verified).
   - Entries collapse and expand (full args/output on expand). Search field. Copy (one entry, or the whole run as text).
2. **Browser:**
   - the live view (the newest `browser_frame`, aspect fit);
   - read-only address bar (url, title);
   - tab list (from `browser_status`, refreshed on `page` and `takeover_*` events);
   - **Take over** button (`take_over`) / **Hand back** button (`takeover_done`; when a takeover question is open, its `takeover_id`).
   - During a takeover: banner "You have the browser: it's in front. Do what the page needs, then Hand back." The live view keeps running.
   - With no browser: "No browser open. It starts when Timmy needs the web."
   - Subscribe to `frames` only while this tab is visible and the panel is open. Unsubscribe otherwise.
3. **Chat:**
   - the conversation (your text requests, voice transcripts, Timmy's answers, with times);
   - a text field at the bottom: Enter sends `handle` (text modality).
   - The history persists in `~/.timmy/state/chat.jsonl` (last 500 turns, text only, mode 0600; audio never).
4. **Log:**
   - the audit tail (`audit_tail`, refresh button, filter by kind, newest first);
   - pending confirmations (from `status.pending`, with Allow/Deny that use the same physical-click rule as the card);
   - models and memory (`status.session.models`: loaded models, RAM, idle timers, macOS available).
   - It polls `status` every 2 s only while this tab is visible.

**Accessibility:** VoiceOver labels on all controls; no animation at idle; Reduce Motion respected.
**Idle CPU must stay ≈ 0 with the panel closed.**

## 4. Demo (acceptance)

1. Serve the mock site: `eval/web/server.py`, on 127.0.0.1.
2. Run a core that allows that host: `safety.domains.allow` with the demo port.
3. The user asks, via double-tap ⌘: "Sign in to my Fernhill account at <base>/login.html and tell me my points balance."
4. The panel opens on Browser at the login wall. The user takes over in the real window, logs in with any test name/password, and presses Hand back.
5. Timmy resumes and reads the balance.
