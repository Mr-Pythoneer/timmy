# Timmy.app

The always-running menu-bar app (Phase 6, `docs/phase6-contracts.md`). It is
three things in one signed bundle:

- **The dot** (`NSStatusItem`, Core Animation only, no animation while idle),
  the hotkeys (listen-only event tap), voice capture (VoiceKit), and the
  transient UI: top bar, confirmation and takeover cards, the panel (Phase 7),
  onboarding and Settings windows.
- **A client of the Python core** over `~/.timmy/run/core.sock` (`docs/ipc.md`).
  It spawns the core on first use and drops the connection after 30 s idle.
- **The bridge**: privileged operations for the core over
  `~/.timmy/run/bridge.sock` (unchanged since Phase 2, see Methods below).

- Bundle: `app/Bridge/build/Timmy.app` → installed to `~/Applications/Timmy.app`,
  id `io.github.mrpythoneer.timmy` (same as the old "Timmy Bridge", so grants carry over), `LSUIElement=1`
- Logs: `~/.timmy/logs/app.log` (UI, hotkeys, core connection; never key or request text),
  `~/.timmy/logs/bridge.log` (bridge RPC), `~/.timmy/logs/core.log` (a core the app spawned)
- Python client of the bridge: `timmy_core.bridge.BridgeClient`. Note: its
  `DEFAULT_APP` still points at `build/Timmy Bridge.app`; with Timmy.app always
  running the socket is up, so the relaunch path is only a fallback
  (set `TIMMY_BRIDGE_APP=~/Applications/Timmy.app` until the core is updated).

## Build, test, install

Needs Xcode (Swift 6) and the "Apple Development" signing identity
(`security find-identity -v -p codesigning`).

```sh
app/Bridge/build.sh            # swift build (release, arm64) + sign + verify → build/Timmy.app
app/Bridge/install.sh          # build.sh, stop a running Timmy / Timmy Bridge, copy to ~/Applications, open it
app/Bridge/install.sh --no-build --no-open
cd app/Bridge && swift test --scratch-path build/.swiftpm-test   # TimmyLogic unit tests (XCTest)
```

`build.sh` signs with the hardened runtime and `Timmy.entitlements`; set
`TIMMY_SIGN_IDENTITY` to a SHA-1 or name to use another identity (this makes
macOS forget the grants, see below). The app registers itself as a login item
(`SMAppService.mainApp`) when it runs from `~/Applications` with "Start Timmy
when I log in" on (default); toggle in Settings or onboarding.

It never quits on its own. `-idleQuitSeconds N` (old bridge behaviour) still
works when passed explicitly. To stop it: Quit in the dot's menu (also sends
`shutdown` to the core), or `kill <pid>` (SIGTERM removes the socket).

### Hotkeys

From `~/.timmy/config.yaml` (flat lines under `hotkeys:`), overridden by Settings:

```yaml
hotkeys:
  voice: cmd+f4          # or ctrl+opt+space, cmd+f5; press again to send, Esc discards
  text: double_tap_cmd   # or a combo like ctrl+opt+t
  window_ms: 350         # double-tap: 2nd ⌘ press within this of the 1st; each press shorter than it
  stop: ctrl+opt+escape  # stop the core's request, close the mic, hide the bar
```

The voice key while Timmy speaks stops the speech (barge-in); while it thinks
or acts it is ignored. Double-tap ⌘ opens a text field in a non-activating
panel: you type to Timmy without leaving your app.

### The panel (Phase 7, `docs/phase7-contracts.md` §3)

Click the dot (or "Show details" in the bar) to open it; it also opens by
itself on the Browser tab when a page needs you (`needs_user`,
`takeover_request`, `takeover_start`). A floating, resizable, non-activating
window: size and place are remembered (`TimmyPanel` frame autosave); Esc (while
it has focus) or the close button hides it. The header shows the request, the
elapsed time, the state and **Stop**.

| Tab | What | Core traffic |
|---|---|---|
| Thinking | Timeline of the current (or last) run: route, plan, each tool call (args, result, duration, tier, ✓/✗), confirmations, injection flags in amber, takeovers, final. Click a row to expand; search; Copy run / right-click Copy Entry. | events only |
| Browser | Live view (newest `browser_frame`, aspect fit, view-only), read-only address and title, tab list, **Take over** / **Hand back**, banner while you have the browser. | `frames {on}` **only while this tab is visible and the panel open**; `browser_status` on show and on `page`/`takeover_*`/`browser_*` events; `take_over`; `takeover_done` |
| Chat | Your text requests, voice transcripts and Timmy's answers, with times; a text field (Return sends a text `handle`) that types without activating Timmy; Clear. | `handle` |
| Log | Pending questions with Deny / Allow, models and memory, the audit tail (kind filter, Refresh, newest first; right-click Copy Record). | `status` every 2 s **only while this tab is visible**; `audit_tail` on show / Refresh |

- The panel's look-only calls (`frames`, `browser_status`, `status`, `audit_tail`) connect
  to a running core but never start one. While the panel shows Browser or Log the
  30 s idle disconnect waits; once it closes, it runs as before.
- A core without the Phase 7 methods (`unknown_method`) gets a "needs a newer
  Timmy core" note in place of the live view / audit log.
- **Hand back** and **Allow** are real-click-only (`HumanOnlyButton`): a click must
  come from the HID system and land ≥ 0.8 s after the button appeared; keyboard
  presses, `performClick` and accessibility presses (`AXPress`, e.g. the agent's own
  `ax_act`) are refused and logged. No input is ever forwarded to the browser:
  at a takeover you use Timmy's real Chromium window.
- Chat history: `~/.timmy/state/chat.jsonl`, one JSON turn per line, last 500 turns,
  text only, mode 0600 (directory 0700). app.log never gets chat text or audit
  entries.
- Nothing runs while the panel is closed: no timers, no frame stream, and the last
  frame is dropped from memory.

### Launch arguments (testing)

`open ~/Applications/Timmy.app --args …` (only when Timmy isn't already running):

| argument | effect |
|---|---|
| `-voiceDryRun YES` | voice key never opens the mic; fake transcript "what's my battery at" after 1 s; voice requests are sent `muted` |
| `-debugDotState <idle\|listening\|thinking\|acting\|speaking\|needs_you\|error>` | pin the dot (also: ⌥-right-click → Debug) |
| `-debugMenu YES` | always show the Debug submenu |
| `-debugShow <confirm\|confirm3\|confirm-list\|takeover\|bar-input\|bar-listening\|bar-status\|bar-answer\|panel\|panel-<tab>\|onboarding\|settings\|settings-apps>` | show one piece of UI with sample data (nothing is sent); `panel-browser` etc. opens the panel on a tab |
| `-debugSnapshot <png>` | with `-debugShow onboarding\|settings\|settings-apps`: draw that window into a PNG (`settings-apps` draws the Default apps tab in both looks, never shows it, and checks that changes are saved) |
| `-debugRenderDots <png>` | draw all 7 dot states (dark and light menu bar) into a PNG |
| `-debugInput YES` | log the text field's length (never its text) |
| `-coreServeArgs "--dry-run"` | extra args when the app spawns `timmy-core serve` |
| `-coreSocket <path>` | talk to the core on this socket instead of `~/.timmy/run/core.sock` (a spawned core gets `--socket <path>`); chat history then goes next to that socket |
| `-chatHistory <path>` | chat history file (default `~/.timmy/state/chat.jsonl`) |
| `-debugOffscreen YES` | make the panel, bar and cards fully transparent and click-through (automated runs never show anything over what the user is doing; snapshots still draw them) |
| `-debugAsk "<text>"` | send this text request 1 s after launch |
| `-debugPanelShots <dir>` (+ `-debugPanelShotsPrefix p-`) | once a run has finished or gone quiet for 3 s, draw each panel tab into `<dir>/p-<tab>.png` |
| `-debugSelfTest panel\|confirm` | after the shots, drive the panel in-process (Hand back refusals, hand back, take over, tab switches, close; or the Log tab's Deny) and log `selftest: PASS/FAIL` lines |
| `-idleQuitSeconds N` | quit after N s with no bridge client |

### Testing the panel with a fake core

`tools/fake_core.py` speaks protocol v1 plus the Phase 7 methods on a socket you
choose and replays a scripted run (`--scenario browser`: a login wall with a
takeover; `--scenario confirm`: a Tier 2 question), streaming `browser_frame`
JPEGs from `--frames DIR` while subscribed. `--old` answers the Phase 7 methods
with `unknown_method`. It prints each request it gets (method and param names).

```sh
python3 app/Bridge/tools/fake_core.py --socket /tmp/fc.sock --frames /path/to/jpegs &
# quit the installed Timmy first (one instance at a time), then:
open -n app/Bridge/build/Timmy.app --args -coreSocket /tmp/fc.sock -debugOffscreen YES \
    -debugAsk "Sign in to my Fernhill account and tell me my points balance" \
    -debugPanelShots /tmp/shots -debugSelfTest panel
grep selftest ~/.timmy/logs/app.log
```

## Grant permissions

`permissions` only reports status and never prompts. Grant these in
**System Settings › Privacy & Security**, where the app is listed as
**Timmy** (it was "Timmy Bridge" before Phase 6; same grant):

| Permission | Settings list | Needed for |
|---|---|---|
| Accessibility | Accessibility | `ax_tree`, `ax_act`, and posting input (`input_*`) |
| Screen Recording | Screen & System Audio Recording | `screenshot` |
| Input Monitoring | Input Monitoring | the hotkeys (listen-only event tap) |
| Microphone | Microphone | voice (asked the first time you use the voice key) |
| Automation | Automation (per target app) | Apple Events, asked the first time Timmy scripts an app |

To get the prompts (only when the user asks), the core calls
`request_permission {kind}` with kind `accessibility`, `screen_recording`,
`input_monitoring`, `post_events`, `microphone` or `automation`. macOS shows each
system prompt only once; after that use `{kind, mode: "settings"}` to open the
right Settings pane. If the app isn't in a list yet, use the **+** button and
pick `~/Applications/Timmy.app`.

Screen Recording and Input Monitoring only take effect after Timmy restarts.

### Keeping grants across rebuilds

TCC remembers a grant by the app's designated requirement:

```
identifier "io.github.mrpythoneer.timmy" and anchor apple generic and
certificate leaf[subject.CN] = "Apple Development: … (XXXXXXXXXX)" and
certificate 1[field.1.2.840.113635.100.6.2.1] /* exists */
```

Rebuilding with the same bundle id and the same certificate keeps the grants
(TN3127). Ad-hoc signing, a different certificate, or a new bundle id makes
macOS treat it as a new app. If a grant looks stuck after a rebuild, remove
Timmy (or an old "Timmy Bridge" entry) from the list with **−** and add it again.

## Methods

| Method | Params | Result |
|---|---|---|
| `ping` | | `version, protocol, pid, bundle_id, bundle_path, uptime_s, clients, methods` |
| `permissions` | | `accessibility, screen_recording, input_monitoring, post_events` (bool), `microphone` (`granted`/`denied`/`not_determined`/`restricted`), `automation_note` |
| `request_permission` | `kind, mode?=prompt\|settings` | `kind, granted, prompted, opened_settings` |
| `ax_tree` | `pid?` or `bundle_id?` (default: frontmost app), `max_nodes?=300, max_depth?` (default 30 for native UI, 150 inside web content), `include_menus?=false` | `app, bundle_id, pid, lines[], refs (count), truncated, web` (an `AXWebArea` was found), `app_kind` (`native`/`electron`/`chromium`) |
| `ax_act` | `ref, action, value?, pid?` (default: app of the last `ax_tree`) | `done, ref, action, pid` |
| `screenshot` | `target?=screen\|window, pid?, window_id?` | `path, w, h` (pixels), `scale, origin` (points), `target`, plus `display_id` or `window_id, pid, app, title` |
| `ocr` | `path, region?=[x,y,w,h], languages?, min_conf?` | `lines: [{text, box:[x,y,w,h], conf}], w, h` |
| `input_click` | `x, y` (global points), `button?=left\|right\|middle, count?=1` | `done, …` |
| `input_type` | `text` (`\n` = Return, `\t` = Tab) | `done, chars` |
| `input_key` | `keys` like `cmd+shift+4`, or a space-separated sequence `cmd+a delete` | `done, keys` |
| `input_scroll` | `dx?, dy?` (dy > 0 scrolls down), `x?, y?, units?=line\|pixel` | `done, dx, dy` |
| `user_idle_s` | | `seconds` since the last real keyboard/mouse event |
| `calendar_events` | `start, end` (seconds since 1970, at most 100 days) | `events[]` (`title, start, end, all_day, location, calendar`), `truncated`. macOS asks the user the first time |

`ax_tree` lines look like
`[12] AXButton "Save" (840,612,80,24) actions:Press`. The walk is breadth-first,
so a node cap still shows every window's top level. Roots are the focused
window, then the other windows (then the menu bar with `include_menus`). Refs
are valid until the next `ax_tree` of the same app.

Keeping the output compact:
- Empty groups, scroll areas and other containers without text or actions are
  skipped (their children are still walked), as are unlabelled images.
- Single-child chains collapse: a lone empty container is walked through, and a
  lone `AXStaticText` child of a button, link, heading, cell… is folded into its
  parent's line (`AXLink "Docs"` instead of `AXLink` + `AXStaticText "Docs"`).
- Headings show their level as `AXHeading:h2 "Title"`.
- Inside web content, Chromium gives every node `Press` and `ShowMenu`, so
  actions are shown only on real controls (buttons, links, fields, checkboxes,
  tabs, menus…), and text-less groups or zero-size nodes are dropped.

### Electron and Chromium apps

Electron (Claude, Slack, VS Code, LM Studio) and Chromium browsers build their
accessibility tree only when an assistive app asks for it. Before walking,
`ax_tree` sets `AXManualAccessibility = true` on the target app (Electron's
documented switch; harmless elsewhere), and for Chromium browsers and CEF apps
also `AXEnhancedUserInterface = true` (what VoiceOver sets). Electron apps get
only `AXManualAccessibility`, because `AXEnhancedUserInterface` is known to slow
down window moves and animations. The app kind comes from the bundle
(`Contents/Frameworks/Electron Framework.framework`, a Chrome/Chromium/Edge/…
framework, or a known browser bundle id).

The bridge remembers which pids it switched on (logged once per app in
`bridge.log`) and never switches them off. The first `ax_tree` after the switch
waits up to 4 s for an `AXWebArea` to appear (only when the app has a window);
later calls don't wait. Measured 2026-12-20 on the Claude app: 5 lines before
(three windows and a group, no web content), about 360-450 lines with the whole
page after (`max_nodes=2000`), first call about 2-4 s, later calls about 0.1 s. `ax_act` actions: `press`,
`set_value`, `focus`, `show_menu`, `raise`, `confirm`, `cancel`, `increment`,
`decrement`, or a raw `AX…` action name.

Coordinates: `ocr` boxes are pixels of the image, top-left origin. For a
screenshot, image pixel `(px, py)` is screen point
`(origin.x + px/scale, origin.y + py/scale)`, which is what `input_click` takes.

Input calls first check the post-events grant, then refuse with `user_active`
if a real HID event happened in the last 1.5 s. The secret-text filter for
`input_type` lives in the tool layer, not here.

Errors: `permission_denied`, `bad_ref`, `user_active`, `not_found`,
`bad_request`, `internal`. The Python client adds `unavailable`, `timeout` and
`protocol` for its own failures.

## Layout

```
Package.swift                   SwiftPM: executable `Timmy`, library `TimmyLogic`, tests
Sources/TimmyLogic/             pure + unit-tested: hotkey parsing/matching (double-tap ⌘),
                                config.yaml `hotkeys:` block, NDJSON framing, agent state machine,
                                Timeline (Thinking tab), ChatStore (chat.jsonl), audit/status text
Sources/TimmyBridge/App/        main, AppDelegate, AppController (glue), StatusDot, TopBar, Cards,
                                Panel (window, model, subscriptions, self-test) + PanelTabs (the four tabs),
                                Windows (onboarding/settings), HotkeyMonitor,
                                CoreClient, Voice + VoiceKitAdapter, AppSupport, DebugRender
Sources/TimmyBridge/Server/     bridge wire format, socket server, method router
Sources/TimmyBridge/Services/   Permissions, Accessibility, Screenshot, OCR, Input (+ key map)
Tests/TimmyLogicTests/          XCTest: hotkeys, wire, state machine, timeline (recorded event sequences),
                                chat history (temp dir), audit/status text
tools/fake_core.py              fake core for testing the panel (see above)
Info.plist, Timmy.entitlements, build.sh, install.sh
```

VoiceKit (`app/VoiceKit`) is linked by uncommenting the two `VOICEKIT` lines in
`Package.swift`; `App/VoiceKitAdapter.swift` switches on with `canImport(VoiceKit)`.
