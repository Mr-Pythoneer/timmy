# Core IPC protocol (v1)

How the Swift menu-bar app (Phase 6), `timmy-core client`, and scripts talk to the Python core.
The core side is `core/src/timmy_core/ipc/` (`server.py`, `brokers.py`, `client.py`). Phase 4 contract §5 is the binding summary. This file is the full spec.

## Running it

```sh
uv run timmy-core serve [--socket PATH] [--idle-exit SECONDS] [--dry-run] [--workspace PATH]
uv run timmy-core client "what's my battery at?"         # human output, asks on /dev/tty
uv run timmy-core client --json --yes "tidy ~/timmy-sandbox"   # one JSON object per line
uv run timmy-core client --status | --stop | --ping | --shutdown
```

Config keys are optional. They are not in `timmy.example.yaml` yet, so the defaults apply:

| key | default | meaning |
|---|---|---|
| `ipc.socket` | `~/.timmy/run/core.sock` | socket path (`--socket` overrides it) |
| `ipc.idle_exit_s` | `600` | exit after this long with no client and nothing running; `0` means never (`--idle-exit` overrides it) |
| `safety.confirm_timeout_sec` | `20` | default confirmation timeout (deny when it runs out) |
| `browser.takeover_timeout_s` | `600` | how long a takeover waits for the user |

## Transport and security

- **Socket:** an AF_UNIX stream socket at `~/.timmy/run/core.sock`.
  - The directory is created with mode `0700` (and tightened if it already exists).
  - The socket is `chmod 0600` right after `bind`. The 0700 directory covers the gap before that.
  - The path must be shorter than 104 bytes (the macOS `sun_path` limit). A longer one is a clear startup error.
- **Peer check:** every accepted connection is checked with `getpeereid(2)`, called through `ctypes` exactly as `app/Bridge/Sources/TimmyBridge/Server/SocketServer.swift` does.
  - If that call fails, the server falls back to `getsockopt(SOL_LOCAL, LOCAL_PEERCRED)` → `struct xucred`.
  - A different uid, or credentials that can't be read, means the server closes the connection at once and sends no reply.
- **Stale socket:** a socket file left behind by a crashed core is removed at startup.
  - If something still answers on it, startup fails with "another Timmy core is already serving …". The server never steals a live socket.
  - A path that exists but is not a socket is never touched.
- **Clean exit** (idle, `shutdown`, SIGTERM, SIGINT, SIGHUP) runs these steps in order:
  1. Stop accepting connections.
  2. Stop the running request (as `stop` does).
  3. Broadcast a `shutdown` event.
  4. Flush and close the clients.
  5. Call `session.shutdown()` (or `aclose()`/`close()`), whose ModelManager unloads the models and stops llama-server.
  6. Unlink the socket.

## Framing

- One UTF-8 JSON object per line (`\n`), with no length prefix. A single message may be up to 16 MiB. A longer one gets a `bad_request` and the connection is closed.
- Every message carries `"v": 1`. A request with another `v` gets `unsupported_version`. A request with no `v` is treated as v1.
- The server sends three kinds of message:
  - **Reply:** has `id` and `ok`, and no `event`.
  - **Event:** has `event`.
  - Nothing else.

### Request

```json
{"v":1,"id":7,"method":"handle","params":{"text":"open my Downloads","modality":"text"}}
```

- `id` is an integer or string chosen by the client. It is echoed in the reply and in the `req` field of events. A client should use unique ids on its own connection.
- `params` is an object. It may be omitted for methods that take no params.

### Reply

```json
{"v":1,"id":7,"ok":true,"result":{ … }}
{"v":1,"id":7,"ok":false,"error":{"code":"busy","message":"already handling request 3 from client 1 (12 s); send stop first or wait"}}
```

Malformed lines (not JSON, not an object, bad `id`) get an error reply with `"id": null`.

### Event

```json
{"v":1,"event":"tool_call","data":{"tool":"fs_list","args":{"path":"~/Downloads"}},"req":7,"origin":1}
```

- `req` is the id of the `handle` request that caused the event, or `null` if no request was running.
- `origin` is the connection serial of the client that sent that request. A client learns its own serial from the `conn` field of `ping`.
- **Every event goes to every connected client.** A UI that wants only its own request's events filters on `origin == my conn`.
- Non-JSON values in session events (Paths, sets, dataclasses, enums) are converted: a Path becomes a string, a set becomes a sorted list, a dataclass becomes an object.

## Methods

Every request runs in its own task, so `ping`, `status`, `stop`, `confirm_reply`, `takeover_done` and `shutdown` are always answered at once, even while a `handle` is running. **Only one `handle` runs at a time, across the whole server.** A second one gets `busy`, even from the same client.

### `ping`

```json
→ {"v":1,"id":1,"method":"ping"}
← {"v":1,"id":1,"ok":true,"result":{"pong":true,"protocol":1,"version":"0.1.0","pid":4242,"conn":3,"uptime_s":12.5,"clients":2,"busy":false}}
```

`conn` is this connection's serial, which tags its requests' events as `origin`.

### `status`

```json
→ {"v":1,"id":2,"method":"status"}
← {"v":1,"id":2,"ok":true,"result":{
     "busy":true,
     "request":{"req":7,"origin":3,"text":"open my Downloads","running_s":4.1},
     "pending":[{"kind":"confirm","id":"9f1c2ab04e11","event":"confirm","req":7,"expires_in_s":15.2}],
     "clients":2,"conn":3,"pid":4242,"uptime_s":80.0,"idle_exit_s":600.0,
     "memory":{"core_rss_gb":0.21,"macos_available_gb":9.8},
     "session":{"models":{…ModelManager.status()…},"router":{"enabled":false}},
     "router":{"enabled":false},"dry_run":false}}
```

- `session` is whatever `TimmySession.status()` returns, if the session has one.
- Without it, the server falls back to `models` (from `session.manager.status()`) and `router` (from `session.cfg`).
- `serve` always adds the top-level `router` and `dry_run` keys.

### `warm`

The user started talking or opened the text field. The core starts loading the tool model right away, if enough memory is free, and answers at once: `{"warming": true}`. It never unloads anything for this.

### `handle`

Params:

- `text` (required): a non-empty string.
- `modality`: `"text"` (default) or `"voice"`.
- `image`: optional. It must be an absolute path to a file that exists.
- `muted`: optional bool (default false). A muted voice request is shown, not spoken (Phase 6).
- `via`: optional, `"phone"` or `"robot"`: the request came through another door than this Mac (D-63).
  - `"robot"` could be anyone in the room, so trust mode and "always allow" don't count: every Tier 2 action asks, on the Mac and on a paired phone.
  - `"phone"` is your own paired phone.
  - For both, questions wait 120 s, not 20 s: you may have to walk to the Mac.

Unknown params are a `bad_request`.

The reply comes **when the request finishes**, after all its events:

```json
→ {"v":1,"id":7,"method":"handle","params":{"text":"how much disk is free?","modality":"voice"}}
← {"v":1,"event":"route","data":{"route":"tool","categories":["os"],"source":"rules","confidence":0.95,"reason":"live Mac state"},"req":7,"origin":3}
← {"v":1,"event":"tool_call","data":{"tool":"disk_usage","args":{}},"req":7,"origin":3}
← {"v":1,"event":"tool_result","data":{"ok":true,"output":"212 GB free of 494 GB"},"req":7,"origin":3}
← {"v":1,"event":"final","data":{…},"req":7,"origin":3}
← {"v":1,"id":7,"ok":true,"result":{
     "text":"You've got 212 GB free.","summary":"212 GB free of 494 GB","route":"tool","spoken":true,
     "final":{"summary":"212 GB free of 494 GB","verified":["read df"],"not_verified":[],"needs_user":null,"steps":2,"stopped":null}}}
```

- `result` is the session's `Reply(text, summary, route, final, spoken)` as JSON.
- `final` is the agent's `FinalAnswer`, or `null` on the chat path. Fields the session adds later pass through unchanged.

Errors:

- `busy`: another request is running.
- `bad_request`: the params are wrong.
- `stopped`: the request was cancelled by `stop` or a shutdown.
- `internal`: `handle` raised. The message is `ExceptionType: text`.
- `shutting_down`.

If the client that sent `handle` disconnects, **the request keeps running**, and its events still go to the other clients. `stop` (from any client), a shutdown, or the request's own end finishes it. The idle timer doesn't run while a request is running.

### Spoken replies (Phase 6)

After a `handle` with `modality:"voice"` whose result has `spoken:true` (and `muted` not set), the core sends the reply **first**, then speaks `spoken_text(summary or text)` through Kokoro:

```json
← {"v":1,"event":"speech_start","data":{"text":"You've got 212 GB free.","req":7},"req":7,"origin":3}
← {"v":1,"event":"speech_sentence","data":{"text":"You've got 212 GB free.","index":0,"audio_s":1.71,"req":7},"req":7,"origin":3}
← {"v":1,"event":"speech_end","data":{"req":7,"stopped":false,"stop_latency_s":null,"first_audio_s":0.28},"req":7,"origin":3}
```

- `speech_sentence` (Phase 8) comes as each sentence starts to play: `index` counts from 0, `audio_s` is how long it lasts. A sentence that never plays (barge-in) has none. The `text`s are pieces of `speech_start`'s text.
- One utterance at a time; a new `handle` silences the previous one (its `speech_end` has `stopped:true`).
- `serve --no-speech` never speaks. `status.result.speaking` says whether it is speaking now.
- The idle timer doesn't run while it speaks.

### Panel methods (Phase 7, `docs/phase7-contracts.md` §2)

| Method | Params | Result |
|---|---|---|
| `frames` | `on: bool` | `{on, browser_open}`. This connection receives `browser_frame` events (`{jpeg: base64, w, h, url, seq}`), at most 5/s, newest wins. A connection more than 3 messages behind skips frames. The screencast runs only while someone is subscribed. A disconnect unsubscribes. |
| `browser_status` | – | `{open, headless, url, title, tabs: [{index, url, title, active}], takeover, takeover_reason}` |
| `take_over` | `reason?` | `{taken}`. The user takes the browser: the window comes to the front, and the agent's next browser action waits for the hand-back (`browser.takeover_timeout_s`, then `TakeoverActive`). |
| `takeover_done` | as above | With no open takeover question, it ends a user-initiated takeover (`user_takeover: true`). |
| `audit_tail` | `n` (1..500, default 200), `kinds?` | `{entries}`: the newest audit records, newest last, without `hash`/`prev`. |

Browser events forwarded as session events: `browser_launched`, `takeover_start` (`by: agent|user`), `takeover_end`, `browser_closed`, `browser_idle_close`, `dialog`, `tab_opened`, `page` `{url}` (≤ 2/s), `request_blocked`, `download_refused`.

### `stop_speech`

Barge-in: silences the current speech within one 20 ms audio block. `{"stopped": true}`, or `false` if nothing was playing.

### `stop`

Cancels the running request (the kill switch). The server:

1. Calls `session.stop()` (for example, to close the browser) and cancels the `handle` task at its next `await`.
2. Answers every open confirmation and takeover with no (`by: "stopped"`).
3. Waits up to 1 s for the request to unwind.

```json
→ {"v":1,"id":9,"method":"stop"}
← {"v":1,"id":7,"ok":false,"error":{"code":"stopped","message":"stopped before it finished"}}   (to the handle's client)
← {"v":1,"id":9,"ok":true,"result":{"stopped":true,"req":7,"origin":3}}
```

When nothing is running: `{"stopped":false,"req":null,"origin":null}`. `stop` also silences speech (`speech_stopped`).

### `confirm_reply`

Params: `confirm_id` (string) and `allow` (bool), both required. Optional `remember` (bool): with `allow:true`, also "always allow this kind" (the result has `remembered:true`). Only allowed when the ask's `rememberable` is true (never Tier 3, never after untrusted content); otherwise `bad_request`. See `core/src/timmy_core/safety/remembered.py` and `timmy-core allowed list|forget <rule>|forget-all`.

```json
→ {"v":1,"id":11,"method":"confirm_reply","params":{"confirm_id":"9f1c2ab04e11","allow":true}}
← {"v":1,"id":11,"ok":true,"result":{"accepted":true,"confirm_id":"9f1c2ab04e11","allow":true}}
```

- An id that doesn't match an open confirmation (already answered by another client, timed out, or stopped) gets the error `not_found`.
- The first answer wins.

### `takeover_done`

Params:

- `takeover_id`: optional string. When omitted, the reply goes to the one open takeover.
- `cancel`: bool, default `false`. `true` means the user gave up, and the agent stops with `user_takeover_cancelled`.

```json
→ {"v":1,"id":12,"method":"takeover_done","params":{"takeover_id":"0c55d1e7a2b9"}}
← {"v":1,"id":12,"ok":true,"result":{"accepted":true,"takeover_id":"0c55d1e7a2b9","cancel":false}}
```

If no takeover is open, the reply is the error `not_found`.

### `forget`
No params. The user cleared the conversation: the core drops its last turns, in memory and in `~/.timmy/state/session.json`. Reply `{"forgotten": true}`; `busy` while a request runs.

### `shutdown`

Replies `{"shutting_down":true}`, then runs the clean exit described above. The app uses this when the user quits Timmy.

## Events

**Session events** are passed through as `{event: kind, data}`. The kinds come from the Phase 2–4 contracts:

| kind | data (main fields) |
|---|---|
| `route` | `route`, `categories`, `needs_vision`, `needs_browser`, `confidence`, `source`, `reason`, `ms` |
| `plan` | `text` |
| `thinking` | `text` |
| `tool_call` | `tool`, `args` |
| `decision` | `action`, `tier`, `rule`, `reason` |
| `confirm` (loop note) | `approved`: the result of an ask, sent after it. It has no `confirm_id`. |
| `tool_result` | `ok`, `output` |
| `needs_user` | `reason`, `url` |
| `takeover` (loop note) | `handed_back` |
| `injection_flag` | `source`, `matches` |
| `budget` | `which`, `detail` |
| `error` | `where`, `error` |
| `chat_token` | `text` (streamed persona reply) |
| `answer_token` | `text`: the next piece of the tool route's final answer (see "Streamed answers") |
| `answer_reset` | `why`: the answer text streamed so far doesn't count. Clear it. |
| `escalation` | what was escalated, and why |
| `quick_answer_made` | Timmy will answer this question without the agent from now on (D-68): `question`, `tool` |
| `final` | the final answer |

### Streamed answers (Phase 8, `docs/phase8-contracts.md` §1)

On the tool route the answer is sent as `answer_token` events while the model writes it: the decoded `summary` of its `final_answer` call, or its plain text when it answers without one.

```json
← {"v":1,"event":"answer_token","data":{"text":"You've got"},"req":7,"origin":3}
← {"v":1,"event":"answer_token","data":{"text":" 212 GB free."},"req":7,"origin":3}
← {"v":1,"event":"final","data":{"summary":"You've got 212 GB free.", …},"req":7,"origin":3}
```

- Append each `text`. On `answer_reset`, clear what you have: the text came before a tool call, another call in the same turn failed, a tool call was malformed, the run stopped, or a bigger model tries again.
- The texts since the last reset, joined and trimmed, equal the final `summary`. The reply to `handle` is still the authority: show it when it arrives.
- `verified`, `not_verified`, `needs_user`, other tools' arguments and `<think>` text are never streamed.
- The tokens are the model's own, as they arrive. A backend that can't stream sends no `answer_token`, only `final` and the reply.
- They are not written to the audit log or any log. Clients shouldn't log them either.

The server adds these events itself:

| event | data | when |
|---|---|---|
| `confirm` (ask) | `confirm_id`, `plain`, `tier`, `require_click`, `always_ask`, `rememberable`, `source`, `tool`, `args` (redacted, ≤300 chars each), `reason`, `rule`, `timeout_s` | the agent needs a yes. Answer with `confirm_reply`. |
| `confirm_closed` | `confirm_id`, `allow`, `by`: `answered` \| `timeout` \| `stopped` | the question is over. Every UI should dismiss its dialog. |
| `takeover_request` | `takeover_id`, `reason`, `url`, `timeout_s` | a page needs the user (login, CAPTCHA). Show the browser, then send `takeover_done`. |
| `takeover_closed` | `takeover_id`, `handed_back`, `by`: `handed_back` \| `cancelled` \| `timeout` \| `stopped` | the takeover is over |
| `shutdown` | `reason` | the core is exiting |

**Telling the two `confirm` events apart:** the ask has `confirm_id`, and the loop's after-the-fact note has `approved`. The name `confirm` for the ask is fixed by the Phase 4 contract.

## Confirmation flow

1. The agent loop's policy returns ASK, and it calls `IpcBroker.ask(ConfirmRequest, timeout_s)`. The timeout comes from the loop, or from `safety.confirm_timeout_sec` by default.
2. The server broadcasts `confirm` with a fresh `confirm_id`.
   - A client that connects while the question is open gets it replayed, with the time left as `timeout_s`.
   - `status.pending` lists open questions.
3. A UI shows `plain` plus the details.
   - **`require_click: true` (Tier 3) must be a deliberate click, never voice.** The CLI asks for the full word `yes`.
   - `always_ask` items (downloads) must never be auto-allowed.
   - If `source` is set, show a warning that this follows untrusted content.
4. The UI sends `confirm_reply {confirm_id, allow}`.
5. **No reply within `timeout_s` means deny.** So do `stop` and a shutdown.
6. `confirm_closed` goes to everyone, and `ask` returns the bool to the session.

A UI should send its answer a little before `timeout_s` runs out; the CLI answers 1 s early. A late answer gets `not_found` and changes nothing.

## Takeover flow

1. A tool reports `needs_user`. The loop emits `needs_user`, brings the browser on-screen, and calls `IpcTakeoverBroker.handoff(reason, url)`.
2. The server broadcasts `takeover_request`. The UI tells the user what the page needs; the user does it in the browser window.
3. The UI sends `takeover_done` (`cancel: true` if the user gave up).
4. The timeout (`browser.takeover_timeout_s`, 600 s), `stop`, or a shutdown all count as not handed back.
5. `takeover_closed` goes to everyone. On hand-back the loop re-snapshots and continues.

## Timeouts summary

| what | default | on expiry |
|---|---|---|
| confirmation | `safety.confirm_timeout_sec` = 20 s, or the loop's value | deny |
| takeover | `browser.takeover_timeout_s` = 600 s | cancel |
| `stop` grace | 1 s for the request to unwind; `session.stop()` gets up to 1 s more | logged |
| closing Timmy.app's bar or panel | the app sends `shutdown` at once (D-56) | clean exit |
| idle exit | `ipc.idle_exit_s` = 600 s with no client, no running request, no open question | clean exit |
| session shutdown | 30 s | logged, exit continues |
| `CoreClient.call` | 10 s (none for `handle`) | client error `timeout` |
| slow client | 10,000 queued outbound messages | that client is dropped |

## Errors

| code | meaning |
|---|---|
| `bad_request` | not JSON or not an object, bad `id`, missing `method`, `params` not an object, missing or invalid params, or a line over 16 MiB |
| `unknown_method` | the method isn't one of `ping status handle stop stop_speech confirm_reply takeover_done shutdown frames browser_status take_over audit_tail forget` |
| `unsupported_version` | `v` isn't 1 |
| `busy` | a `handle` is already running |
| `stopped` | the `handle` was cancelled by `stop` or a shutdown |
| `not_found` | no open confirmation or takeover with that id |
| `shutting_down` | a `handle` arrived during shutdown |
| `internal` | an unexpected exception (the message has its type and text) |

Client-only codes (`CoreClient`):

- `unavailable`: can't connect, or the connection dropped.
- `timeout`.
- `protocol`: a malformed reply.

## When the core dies
A normal exit always broadcasts `shutdown` first. If the connection closes without it, the core crashed. The app then says so, starts a new core at once (at most once a minute) and never sends the interrupted request again, because part of it may already have happened. The new core stops model servers the dead one left behind and picks up the conversation if it is under 30 minutes old (`core/src/timmy_core/recovery.py`).

## Versioning

- `v` is the protocol major version, currently 1. `ping.protocol` reports it.
- Additive changes keep `v: 1`: new methods, new optional params, new event kinds, new result or data fields. **Clients must ignore unknown fields and unknown event kinds.**
- Anything that changes or removes existing meaning bumps `v`. The server would then accept both versions for at least one release, and reply `unsupported_version` to anything else.

## CLI client behaviour

`timmy-core client "<text>"`:

- **Startup:** it connects, pings to learn its `conn`, and sends `handle`.
- **Output:** events are printed to stderr, in the same format as `timmy-core run`, and the answer goes to stdout.
- **Its own questions:** it answers only confirmations and takeovers whose `origin` is its own connection. Everything else is shown as information only.
  - Answers are read from `/dev/tty` (never stdin), in a daemon thread.
  - No answer before `timeout_s - 1` means deny or cancel. Tier 3 needs the full word `yes`.
- **`--yes`** auto-allows plain Tier 2 asks only: never Tier 3, never `always_ask`.
- **`--json`:** stdout carries one JSON object per line, for every event it receives plus a final line:
  - `{"ok":true,"result":{…}}` when the request finishes;
  - `{"ok":false,"error":{…}}` when it fails.

  Questions are still asked on `/dev/tty`. With no terminal, the answer is no.
- **Ctrl-C** sends `stop`. A second Ctrl-C leaves without waiting.
- **Exit codes:**

  | code | meaning |
  |---|---|
  | 0 | done |
  | 1 | failed, or the agent stopped early |
  | 2 | the core can't be reached, or the request is bad or busy |
  | 130 | interrupted |
