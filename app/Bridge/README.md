# Timmy Bridge

A faceless macOS app (no window, no Dock icon) that holds Timmy's macOS
permissions and serves privileged operations to the Python core over a Unix
socket. In Phase 6 it grows into the full menu-bar `Timmy.app`; the bundle id
stays the same so permission grants carry over.

- Bundle: `app/Bridge/build/Timmy Bridge.app`, id `io.github.mrpythoneer.timmy`, `LSUIElement=1`
- Socket: `~/.timmy/run/bridge.sock` (dir `0700`, socket `0600`, same-uid peers only)
- Log: `~/.timmy/logs/bridge.log`
- Python client: `timmy_core.bridge.BridgeClient`
- Protocol: `docs/phase2-contracts.md`, section "Bridge protocol"

## Build

Needs Xcode (Swift 6) and the "Apple Development" signing identity
(`security find-identity -v -p codesigning`).

```sh
app/Bridge/build.sh
```

This runs `swift build -c release --arch arm64` (scratch dir under `build/`),
assembles `build/Timmy Bridge.app`, signs it with the hardened runtime and
`Timmy.entitlements`, and verifies the signature. Set `TIMMY_SIGN_IDENTITY` to a
SHA-1 or name to use another identity (this makes macOS forget the grants, see below).

Check the signature:

```sh
codesign -dv --verbose=4 "app/Bridge/build/Timmy Bridge.app"
codesign -d -r- "app/Bridge/build/Timmy Bridge.app"      # designated requirement
codesign --verify --deep --strict "app/Bridge/build/Timmy Bridge.app"
```

## Run

The core launches it on demand (`BridgeClient.ensure_running()` runs
`open -g -a <absolute path>`). By hand:

```sh
open -g -a "$PWD/app/Bridge/build/Timmy Bridge.app"
```

`open -a` needs an absolute path (or the app name once LaunchServices knows it).
Launching through LaunchServices matters: TCC then attributes permissions to
Timmy Bridge, not to Terminal or Python.

It quits by itself after 30 minutes with no client connected. For testing,
`open -g -a … --args -idleQuitSeconds 60`. To stop it: `kill <pid>` (SIGTERM
removes the socket), or quit it from Activity Monitor. A stale socket left by
a crash is removed on the next launch.

## Grant permissions

`permissions` only reports status and never prompts. Grant these in
**System Settings › Privacy & Security**, where the app is listed as
**Timmy Bridge**:

| Permission | Settings list | Needed for |
|---|---|---|
| Accessibility | Accessibility | `ax_tree`, `ax_act`, and posting input (`input_*`) |
| Screen Recording | Screen & System Audio Recording | `screenshot` |
| Input Monitoring | Input Monitoring | reserved for later (global hotkey / listening to events) |
| Microphone | Microphone | voice (later phases) |
| Automation | Automation (per target app) | Apple Events, asked the first time Timmy scripts an app |

To get the prompts (only when the user asks), the core calls
`request_permission {kind}` with kind `accessibility`, `screen_recording`,
`input_monitoring`, `post_events`, `microphone` or `automation`. macOS shows each
system prompt only once; after that use `{kind, mode: "settings"}` to open the
right Settings pane. If the app isn't in a list yet, use the **+** button and
pick `app/Bridge/build/Timmy Bridge.app`.

Screen Recording and Input Monitoring only take effect after the bridge
restarts (`kill <pid>`; the core relaunches it).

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
Timmy Bridge from the list with **−** and add it again.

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
Package.swift                 SwiftPM, one executable target (Swift 5 language mode)
Sources/TimmyBridge/App/      main, AppDelegate (idle quit, signals), paths, log
Sources/TimmyBridge/Server/   wire format, socket server, method router
Sources/TimmyBridge/Services/ Permissions, Accessibility, Screenshot, OCR, Input (+ key map)
Info.plist, Timmy.entitlements, build.sh
```
