# Timmy AI — Plan (Phase 0, v0)

*Written 2026-12-20. Status: **approved 2026-12-20**, with §13 items 1 and 3 switched on.*

Every version number, model name, flag and API below was checked against an official source today; the source links are in [DECISIONS.md](DECISIONS.md). Every **RAM or speed number below is an estimate** until Phase 1 measures it on this Mac. Estimates are marked "~".

---

## 1. What we're building, in one paragraph

Timmy is a small helper that lives in your menu bar as a dot. Press ⌘F5 and talk, or double-tap ⌘ and type. A tiny model decides whether you're just chatting (it answers itself, with jokes, because he's Timmy) or asking him to *do* something. For doing things, a 4-billion-parameter model (Qwen3.5-4B) runs an agent loop. It can use your Mac (shell, AppleScript, Shortcuts, the accessibility tree, mouse and keyboard), its **own** Chromium browser, and a large toolbox that it opens one drawer at a time. Answers type out in a glass bar at the top of the screen and are spoken aloud only if you spoke. When you're not using him, nothing heavy is running.

## 2. Your Phase 0 answers, and what they changed

| You said | What the plan does |
|---|---|
| M4 Air, 24 GB, macOS 26.7.3 (I measured these) | Budget designed for 8 GB active, with 16 GB as the minimum. The SDK in Xcode 26.6 is **macOS 26.5**, so we only use APIs available there. |
| Prowl was the transcription reference | Prowl (MIT, yours) used Apple's on-device speech through a Swift helper. Timmy keeps the idea and upgrades to Apple's newer **SpeechTranscriber** (macOS 26). It reuses Prowl's lesson that the microphone has to be owned by a signed `.app`, not a script. |
| A: share vision with the tool model | Default is shared. Phase 1 benchmarks two small screen-reading models against it. |
| B: search via the browser/skills | Search runs in Timmy's own browser (DuckDuckGo html/lite at human pace) plus direct sites. There is no paid API. Google and Bing are **opened for you to drive**, never automated (their terms forbid it). See D-11. |
| C: funny persona | The chat model gets a "Timmy" personality prompt. Jokes are allowed in chat and spoken summaries. They are **never** allowed in confirmations, errors or safety prompts. |
| D: neutral voice | Kokoro TTS, chosen by a listening test in Phase 5. The macOS built-in voice is the fallback. |
| E: no escalation | Off. A manual "try with thinking on" retry is still allowed, since it is the same local model. |
| F: models on the Mac, not the SSD | Everything goes in `~/.timmy/` on the internal disk (~10 GB). The internal disk has 46 GB free. |
| G: workspace roots as written | Kept. Reading is widened a little in D-14, and that needs your OK. |
| H: replace Bob and Jarvis | Phase 9 retires them. Each shutdown (launch agents, OpenClaw gateway) is confirmed with you first. |
| Not always on; models on demand | Only the tiny Swift menu-bar app stays running. The Python core, the model server and the browser **start when you call Timmy and exit when idle**. See D-01. |
| As many tools and permissions as possible; browser and computer use most important | Every macOS permission is requested up front. There are about 10 always-visible tools, plus **unlimited extra tools behind Agent Skills and MCP**, loaded on demand. See D-12. Your hard rules stay, and the reason is in §7. |

## 3. Things the research turned up that you should know

1. **Apple's on-device LLM (Foundation Models) isn't available on this Mac.** My probe returned `deviceNotEligible`. Your Mac is a CH/A (mainland-China) model, and Apple's page says Apple Intelligence arrives there with macOS 27.3. So the tiny chat model has to be a downloaded model. Foundation Models stays an optional path for later.
2. **macOS 27 is already out**, and 27.3 changes the permission model for apps that post mouse and keyboard events. **I recommend staying on macOS 26 while we build.** If you upgrade, the computer-use permission flow will need rework.
3. **Liquid Glass in a floating panel that doesn't take focus tends to look "inactive" (foggy).** People have reported this on Apple's forums, with no fix yet. Phase 6 starts with a one-day spike to test it, and there is a fallback material if it looks bad.
4. **⌘F5 still toggles VoiceOver**, and your F-keys are in standard mode, so ⌘F5 will hit VoiceOver unless you turn that shortcut off. Onboarding walks you through it, and ⌃⌥Space is the fallback.
5. **llama.cpp 1.1.1 has a "router mode"** (one server that loads models by name). It does lazy loading for us, but its memory guard can't see other apps on a Mac, and a "sleeping" model can keep its RAM. So Timmy does the budget and idle-unload logic itself. See D-02.
6. **Screen Recording permission re-asks about monthly.** macOS forces this and nothing can turn it off. Timmy captures the screen only when needed.
7. **Python 3.15 is your default, but several libraries stop at 3.13 or 3.14**, so the core is pinned to **3.13** with uv.
8. **LM Studio, Ollama and the OpenClaw gateway are running right now.** They can hold GBs of RAM. Timmy's memory check counts them, and Phase 9 offers to switch off the ones Timmy replaces.

## 4. Architecture

```
┌──────────── Timmy.app (Swift, signed, the ONLY thing always running, target < 50 MB, ~0% CPU) ───────────┐
│ Dot (NSStatusItem) · Hotkeys (listen-only event tap) · Mic + Apple SpeechTranscriber · Glass bar · Panel │
│ Holds ALL macOS permissions: Accessibility, Input Monitoring, Screen Recording, Microphone, Automation    │
│ "Bridge" service: AX tree / AX actions / CGEvent input / ScreenCaptureKit / Vision OCR / TTS fallback    │
└───────▲────────────────────────────────────────────────────────────────────────────────▲────────────────┘
        │ ~/.timmy/run/core.sock (newline-delimited JSON, {"v":1,...})                     │ frames.sock (JPEG)
        │ Timmy.app spawns core on first use; core exits after 10 min idle                  │
┌───────▼──────────────── timmy-core (Python 3.13, uv) — runs ONLY when summoned ─────────────────────────┐
│ Router → chat path (tiny model, persona) │ Agent loop (Qwen3.5-4B) → core tools + skills + MCP servers    │
│ Safety policy (code) · Confirmation broker · Audit log · Model manager · TTS (Kokoro) · Config            │
│ Browser: Playwright Chromium, own profile, started on first browser tool, closed when idle                 │
└───────┬────────────────────────────────────────────────────────────────────────────────────────────────┘
        │ OpenAI-compatible HTTP, 127.0.0.1 only
  llama-server --models-preset (router mode): loads a model by name on first request, Timmy unloads on idle
```

**Why this split:**
- **macOS grants permissions to an app, not a script.** Prowl learned this the hard way. So everything that needs a permission (mic, screen, accessibility, input) lives in the signed Swift app, and Python asks it over a socket. That means Python itself never needs a permission prompt.
- **During the CLI-only phases (2–5)** a minimal version of the app runs as a faceless "bridge" from day one, so permissions are granted once, to the right app, and survive rebuilds. The app is signed with your Apple Development certificate.
- **The always-running part is just the Swift app**, which is needed to hear hotkeys. Everything else is started by it and stops itself.

## 5. Models and roles

| Role | Default (benchmark winner may change it) | Challengers in Phase 1 | Size on disk |
|---|---|---|---|
| tool (agent brain) | **Qwen3.5-4B** Q4_K_M (`unsloth/Qwen3.5-4B-GGUF`), Apache-2.0. Thinking off for tool turns. | LFM3-1.7B (Liquid's own tests claim it beats the 4B at tool calls; we'll see) | 2.74 GB |
| vision / screen | Same Qwen3.5-4B + `mmproj-F16` (shared, 0 extra weights) | LFM3-VL-2B, Holo2-4B (both are screen-element locators) | +0.67 GB |
| chat + router | Pick by test: **LFM3-Omni-2B** (already on your SSD; copy it, no download) vs **Qwen3.5-0.8B** | LFM3-1.7B | 1.26 / 0.53 GB |
| STT | **Apple SpeechTranscriber** + SpeechDetector (VAD). English is already installed, so 0 download and runs outside our RAM. | whisper.cpp `small.en`/`base.en` + Silero VAD | 0 (or 0.06–0.19 GB) |
| TTS | **Kokoro-82M** via kokoro-onnx (Apache-2.0 model) | Kyutai Pocket TTS, Gradium Phonon-31m; AVSpeechSynthesizer fallback | ~0.15 GB |

**Planned downloads (asked for again, one by one, at the start of Phase 1):**

| What | Size |
|---|---|
| Qwen3.5-4B + mmproj | 3.41 GB |
| LFM3-1.7B | 1.10 GB |
| LFM3-VL-2B + mmproj | 1.30 GB |
| Holo2-4B + mmproj | 3.17 GB |
| Qwen3.5-0.8B | 0.53 GB |
| Kokoro int8 + voices | ~0.14 GB |
| Playwright Chromium | ~0.28 GB |
| **Total** | **≈ 10 GB** |

Losing benchmark models get deleted afterwards.

## 6. Memory budget (estimates, measured in Phase 1)

| Component | When | ~RAM |
|---|---|---|
| Timmy.app idle | always | < 50 MB, ~0% CPU (target) |
| timmy-core (Python) | while summoned | ~150–250 MB |
| Qwen3.5-4B + mmproj + KV at 12K (q8 cache) | tool/vision turns | ~3.8–4.4 GB |
| Chat model (LFM3-Omni-2B or Qwen3.5-0.8B) | chat turns | ~0.7–1.5 GB |
| Apple STT | voice turns | outside our process (system-managed) |
| Kokoro TTS | voice replies | ~0.3–0.6 GB |
| Chromium (own profile) | browser tasks | ~0.5–1.5 GB |
| **Worst case, everything at once** | | **~6–8 GB** ✅ fits the 8 GB budget |
| **Idle** | | **just Timmy.app** |

**How the budget is enforced:**
- llama-server runs with `--models-max 2` (tool + chat), pinned context sizes (never auto-fit, which would size to about 18 GB), and `cache-ram 512` (the default is 8 GB!).
- Timmy keeps a measured size table per model and checks free memory *including* LM Studio and Ollama before loading.
- Timmy's own idle timers call `/models/unload`.
- When the Mac is hot or in Low Power Mode, Timmy uses smaller contexts and unloads sooner.

## 7. Safety, and how "max permissions" fits with it

You asked for as much power as possible. Here is how that works:

- **Timmy gets every macOS permission that exists for this kind of app:** Accessibility, Input Monitoring, Screen Recording, Microphone, Automation for any app, and optionally Full Disk Access.
- **He sees a big toolbox:** shell, AppleScript/JXA, Shortcuts, AX, mouse and keyboard, files, browser, plus anything packaged as a skill or MCP server.

**Power is not the same as acting without asking, though.** These stay exactly as your spec wrote them, because they are your hard rules and they protect you from a 4B model being tricked by a web page:

- **Policy decides, not the model.** The tiers and confirmations are code, not model judgement. Tier 3 (sending, deleting forever, paying, changing system settings, anything with credentials) always needs a click.
- **Never enters passwords, card numbers or 2FA codes.** It hands over to you instead.
- **Never touches CAPTCHAs.** It pauses and hands over.
- **No sudo.** It can't edit its own policy or audit log, and can't read the Keychain or browser cookies.

**New option:** a per-session **"trust mode"** switch that auto-allows Tier 2 actions (for example writing outside the workspace, or network commands) until you turn it off. Tier 3 never auto-allows.

## 8. Tools: small core plus drawers you open on demand

Small models get confused by long tool lists, and llama.cpp's grammar builder also breaks above about 58 tools. So:

- **Always visible (~10):**

  | Tool | What it does |
  |---|---|
  | `run_shell` | run a terminal command |
  | `applescript` | run an AppleScript or JXA script |
  | `ui_tree` / `ui_act` | read and press the buttons of the app in front |
  | `screenshot` / `look` | see the screen |
  | `fs_read` / `fs_write` | read and write files |
  | `browser` | a single tool with sub-actions: open, snapshot, click ref, type, read, … |
  | `find_tools` | search the drawers |
  | `activate_skill` | open a drawer |

- **Drawers = Agent Skills** (the open `SKILL.md` format from agentskills.io):
  - Only each skill's name and one-line description sit in the prompt (~50–100 tokens each).
  - The full instructions, and any tools the skill brings, load only when Timmy opens it.
  - Starter drawers: window management, clipboard, notifications, Shortcuts, system info, file search, Notes/Calendar/Reminders/Mail via AppleScript, input fallback (click/type/scroll), downloads, web search, perception (OCR and vision), notes memory.
- **MCP servers as drawers.** Any MCP server (for example Playwright MCP's extra capabilities, or Chrome DevTools MCP for debugging) can be mounted with the official `mcp` 2.4.0 client. It starts only when its skill is opened and stops after.
- **So adding a tool = dropping a folder into `~/.timmy/skills/`.**

## 9. Browser and computer use (your top priority)

**Browser:**
- Playwright 1.66.1 drives **Timmy's own Chromium**, with its profile in `~/.timmy/browser/`. Your Chrome and Safari are never touched.
- **How the model sees pages:** `aria_snapshot(mode="ai")` gives a compact list like `e12 button "Submit"`, and the model acts with `get_by_ref("e12")`. This is the same idea as Vercel's agent-browser and Playwright MCP, but in-process, with no Node.
- **Live view:** Playwright's screencast sends JPEG frames to the panel. Takeover forwards your mouse and keys through Chrome's input API. The message format copies agent-browser's stream protocol (Apache-2.0).
- **CAPTCHA and login pages:** Timmy detects them from known widgets, Cloudflare's `cf-mitigated: challenge` header and "unusual traffic" text. Then he stops, the dot turns amber and the panel opens in takeover mode.

**Computer use:** three ways to act, cheapest first:
1. Accessibility tree. Read buttons by name, press them.
2. AppleScript or Shortcuts.
3. Real mouse and keyboard events, located through OCR or the vision model.

Your own mouse or keyboard movement always pauses Timmy.

## 10. Phases (stop after each one for your "continue")

| # | Phase | Ends with a demo of | ~Sessions |
|---|---|---|---|
| 1 | Model layer + benchmarks | Router-mode llama-server on demand; a report with measured tok/s, TTFT, RAM; tool-call scores for 4B vs 1.7B; screen-locating scores for 3 vision options; chosen defaults | 2 |
| 2 | Core agent + safety + OS/file tools (CLI) + **minimal bridge app** | 20+ OS/file eval tasks pass; destructive tests blocked or confirmed; audit log | 3 |
| 3 | Browser + perception | 20+ browser/perception tasks on local test pages; injection suite all blocked; CAPTCHA pause on a mock page | 3 |
| 4 | Router + chat persona + skills/MCP drawers | 100+ labelled prompts routed; compute per request measured against tool-model-always | 2 |
| 5 | Voice | STT/TTS latency numbers; modality rule tests; voice listening test (you pick) | 2 |
| 6 | Swift app shell | Glass spike first; dot states; hotkeys + onboarding; idle CPU ≈ 0 measured | 2–3 |
| 7 | Panel | Watch a browser task live, take over at a mock login, hand back, resume | 2 |
| 8 | Result bar | Screen recordings of voice and text flows | 2 |
| 9 | Hardening + docs + retire Bob/Jarvis | All suites green; soak test; SETUP/SECURITY/LICENSES final; old assistants switched off (with your OK) | 2 |

**Changes from your spec's order:**
- A minimal permission-holding bridge app is built in Phase 2, not Phase 6, because `ui_tree`, input and screenshots need it.
- The skills/MCP drawer system lands in Phase 4, with the router, because both decide which tools are visible.

## 11. Repo layout

As in your spec §15, with these additions:
- `skills/`: built-in `SKILL.md` drawers
- `app/Bridge/`: the faceless permission holder that grows into Timmy.app
- `config/models.ini`: llama-server presets

Runtime data lives in `~/.timmy/`:

| Path | What it holds |
|---|---|
| `config.yaml` | settings |
| `models/` | model files |
| `browser/` | Timmy's browser profile |
| `skills/` | your own extra skills |
| `audit/` | the audit log |
| `run/` | sockets |
| `notes.md` | durable notes |

## 12. Biggest risks

| Risk | Plan |
|---|---|
| 4B model is too weak for multi-step computer use | Measure first (Phase 1). Thinking-on retry, plan-then-act, tight tool lists, and AX-first actions all help. Be honest in reports. |
| Glass panel looks foggy when not focused | Spike first in Phase 6; fallback material. |
| Permission attribution to child processes | Everything privileged stays in Swift; test each permission separately in Phase 2. |
| macOS 27 upgrade breaks input permissions | Stay on 26 during the build. |
| Search engines block automated queries | DDG html/lite at human pace, direct sites, hand over to you on any challenge; never evade. |
| GPL espeak-ng inside the Kokoro stack | Fine for personal use; documented in LICENSES.md in case you ever distribute. |

## 13. Defaults (as approved 2026-12-20)

1. **Launch at login: ON.** The app is the hotkey listener and costs ~nothing. Models and core still only run when you call Timmy. You can toggle this in Settings.
2. **Bundle ID:** `io.github.mrpythoneer.timmy`. Signed with your Apple Development certificate.
3. **Trust mode** (§7): **ON by default.** Tier 2 actions run without asking, but they are still logged and announced in the thinking panel. Two exceptions still ask:
   - Tier 3 actions, always.
   - Any Tier 2 action that comes right after untrusted content (a web page or file) that tried to steer Timmy. This is your spec's prompt-injection rule (§13.2).
4. **Reading files:** Tier 0 everywhere in your home folder except a blocklist (`~/.ssh`, Keychains, browser profiles, `~/.timmy/audit`, Mail/Messages databases). Your spec only allowed Downloads and Desktop; this follows your "max permissions" note. Writes stay as specified.
5. **Commits:** the repo stays local and nothing is pushed. Commits use your name, per your standing preference.
