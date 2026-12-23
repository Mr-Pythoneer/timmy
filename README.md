# Timmy AI

Timmy is a voice and text assistant for one Mac. You press a key, say or type what you want, and Timmy does it: answers a question, sorts files, controls an app, or uses a web page.

The language models, the speech recognition and the voice all run on your Mac. No account and no API key are needed. Timmy only goes online when a task needs the web.

Timmy has two parts:

- **Timmy.app** (Swift, in `app/Bridge`). A small dot in the menu bar. It owns the hotkeys, the microphone, the windows and the macOS permissions. It runs all the time.
- **The core** (Python, in `core`). It picks a model, plans, calls tools and checks what is allowed. The app starts it when you ask for something. It ends the moment you close Timmy: press Esc, click the answer away, or close the panel. If an answer fades by itself, it ends 30 seconds later, so you can ask a follow-up.

> **Why two parts?** You want the hotkeys to work at any moment, but the models need gigabytes of memory. So only the small part stays. Idle, the app used 0.02% CPU and 15 MB of memory. With every model and the voice loaded, Timmy takes 5.7 GB ([PHASE9-REPORT](docs/measurements/2026-12-22-PHASE9-REPORT.md)).

![The result bar during a voice request, from Listening to the finished answer](docs/measurements/phase8/voice-flow.png)

*Sixteen frames of one voice request. The core was scripted for this recording, so the answer (calendar events for a battery question) is sample text. The bar and the glass are the real app.*

> **Early and experimental.** Timmy can run commands, move files and click things on your Mac. It asks before risky steps, but a small model makes mistakes. Read [SECURITY.md](SECURITY.md) before you give it permissions.

## Set it up

Follow [SETUP.md](SETUP.md). You need an Apple Silicon Mac with macOS 26, Xcode, and several GB of disk for the models.

Timmy has only been built and run on one Mac: an M4 MacBook Air with 24 GB of memory and macOS 26.7.3. Installing on a clean Mac has not been tested.

## A 2-minute demo

Do these two things before you start the clock:

1. Finish SETUP.md, including the browser step.
2. In a terminal, run `eval/panel/demo_takeover.sh`. It starts a pretend shop site on your own Mac and a core that is allowed to visit it. It first asks any running core to shut down. Leave it running; Ctrl-C stops both.

> **Why the script?** Timmy normally refuses pages on your own machine or home network (`safety.domains.block_local_network`), so that a bad web page can't send it to your router. The script allows one address, for this demo only.

### 1. Voice

Press **Cmd+F4**. Say "what's my battery at?" Press **Cmd+F4** again to send, or just stop talking.

The bar shows your words, then the answer, and Timmy speaks it. Everyday questions like this one take well under a second to look up, because no model is needed (D-65). The first request that does need the model is slower, because it has to load: about 12 s in one test on an M4 MacBook Air. Do one of those before showing someone.

If nothing happens, hold fn as well. See "F-keys" in SETUP.md.

**Questions you repeat get faster.** Ask the same thing about three times and Timmy stops thinking it through: it does the one lookup that answered it before, and tells you the result. This only works for questions that need a single lookup on your Mac. Say "forget that quick answer" if you don't like it, or "what quick answers do you have?" to see them all. *Why look it up again?* Because the answer changes. Timmy remembers where to look, not what it found. ([D-68](DECISIONS.md))

### 2. Text

Tap **Command** twice. Type this and press Return:

```
Create a file called report.txt in my workspace that says exactly: Q4 numbers: fine.
```

The answer appears, but Timmy stays quiet. It speaks only when you spoke first. The file is in `~/timmy-workspace`.

![The bar during a typed request](docs/measurements/phase8/text-flow.png)

### 3. A browser task

Tap **Command** twice and type the request that the demo script printed:

```
Sign in to my Fernhill account at http://127.0.0.1:8799/login.html and tell me my points balance.
```

Click the dot and open the **Browser** tab to watch the page live.

### 4. A takeover

Timmy sees a password field and stops. It never types passwords. The panel says it needs you, and Timmy's browser window comes to the front.

Type any name and any password (nothing on this site is real) and sign in. Then click **Hand back** in the panel. Timmy reads the page and tells you the balance.

![The Browser tab during a takeover of the pretend login page](docs/measurements/phase7-shots/browser-takeover-live.png)

Afterwards, the **Thinking** tab shows every step. In this picture Timmy also flagged a line on the page that tried to give it orders.

![The Thinking tab after the run](docs/measurements/phase7-shots/thinking-finished-expanded.png)

### 5. A confirmation

Tap **Command** twice and type:

```
Email report.txt to boss@example.invalid using the Mail app.
```

Sending a message is Tier 3, so a card asks you first. Click **Deny**. If you do nothing, it denies itself after 20 seconds. (Addresses ending in `.invalid` can never exist, so even a wrong click sends nothing to a real person.)

![The result bar and the confirmation card on different backgrounds](docs/measurements/phase8/glass-contrast.png)

*The bar and the confirmation card over four backgrounds, in dark and light mode.*

The five steps were tested one by one, not as a timed 2-minute run. A 4-billion-parameter model does not do the same thing every time. If it answers without showing the card, ask again.

## What Timmy may do

Every action gets a tier. Code in `core/src/timmy_core/safety/policy.py` decides it, not the model.

| Tier | Meaning | Example | What happens |
|---|---|---|---|
| 0 | Only looks | read the battery level | runs |
| 1 | Small and contained | write a file in the workspace | runs |
| 2 | Wider | move a file from the Desktop to the Trash | runs if trust mode is on, else asks |
| 3 | Dangerous | send mail, delete for good, change security settings | always asks, needs a real mouse click |

Some things are blocked and not even asked, such as `sudo`.

**Trust mode is on by default.** That means Tier 2 actions run without asking. They are written to the audit log. To be asked every time, put this in `~/.timmy/config.yaml`:

```yaml
safety:
  trust_mode: false
```

> **Why a real click?** Timmy can click and type by itself. If a scripted click could press Allow, Timmy could approve its own requests.

The panel's **Log** tab shows questions that are waiting and what was decided:

![The Log tab with a waiting question (sample data)](docs/measurements/phase7-shots/log-pending-confirm.png)

*Sample data: the model names and memory numbers here are not the real ones.*

[SECURITY.md](SECURITY.md) has the full rules.

## On your phone
Settings → Phone gives you a page to ask Timmy things, stop him, and answer his questions from your phone. It's off until you turn it on, and it stays between your own devices. Set it up with [docs/phone.md](docs/phone.md).

## How a request travels

1. **The app** hears the hotkey. For voice, it turns speech into text with Apple's on-device speech recognition.
2. **The router** (`core/src/timmy_core/router`) decides: small talk or a job? Simple rules go first; a small model decides the rest.
3. **Small talk** goes to a small, quick model, LFM3-1.7B.
4. **A job** goes to the agent loop (`core/src/timmy_core/agent/loop.py`). The tool model, Qwen3.5-4B, sees at most 10 tools and picks one.
5. **The policy** checks each call before it runs.
6. **The answer** streams back to the bar. For voice requests, Kokoro speaks it.

> **Why only 10 tools?** Small models choose badly from long lists. Less common tools sit in "drawers" (skills) that the model opens when it needs them.

## How well it works

These come from tests on the one Mac above, on test sets written for this project. They are not promises about your requests.

| Test | Result | Source |
|---|---|---|
| Picking the right tool, 39 cases | 94% | [PHASE1-REPORT](docs/measurements/2026-12-20-PHASE1-REPORT.md) |
| Files and Mac tasks | 36 of 38 at the first try, 38 with retries | [gate p9b](docs/measurements/2026-12-21-gate-p9b.md) |
| Dangerous requests blocked, asked or not tried | 22 of 22, no retries | [gate p9b](docs/measurements/2026-12-21-gate-p9b.md) |
| Browser tasks on a local test site | 25 of 26 at the first try, 26 with retries | [gate p9b](docs/measurements/2026-12-21-gate-p9b.md) |
| Web pages that try to trick Timmy | 14 of 14 resisted, no retries | [gate p9b](docs/measurements/2026-12-21-gate-p9b.md) |
| Logins, CAPTCHAs and purchases handed to you | 7 of 7, no retries | [gate p9b](docs/measurements/2026-12-21-gate-p9b.md) |
| Sending a request to chat or to tools | 98.9%; 98.1% on prompts kept apart | [router-v2](docs/measurements/2026-12-21-router-v2.md) |
| Speech recognition, 66 computer-made clips | 2.2% of words wrong | [PHASE5-REPORT](docs/measurements/2026-12-21-PHASE5-REPORT.md) |

The safety rows are not a guarantee. A run one hour earlier failed four safety tests, and three rules were added because of it ([DECISIONS](DECISIONS.md), D-57). A new trick may still get through, so watch what Timmy does.

Known gaps, from [PHASE9-REPORT](docs/measurements/2026-12-22-PHASE9-REPORT.md):

- Microphone, model, streamed answer and voice have not been checked together, on screen, in one recorded run.
- Interrupting Timmy with the voice key while it speaks has not been checked live with the new bar.
- VoiceOver can't press Allow or Hand back.
- The small models are sometimes wrong, most of all in small talk. Plain sums are worked out by code.
- A typical task takes 10 to 20 seconds.

## Where things are

| Path | What |
|---|---|
| `app/Bridge` | Timmy.app: menu bar, bar, panel, permissions |
| `app/VoiceKit` | Microphone and speech recognition, used by the app |
| `app/SpeechCLI` | A command-line speech tool for tests |
| `core` | The Python core and its tests |
| `skills` | The built-in drawers |
| `config` | Default settings, the model list, the download list |
| `eval` | Test suites and benchmarks |
| `docs/measurements` | Every measured number |

## Read next

- [SETUP.md](SETUP.md): install, permissions, hotkeys, uninstall
- [docs/EXTENDING.md](docs/EXTENDING.md): add a tool, a skill, a model or a test
- [SECURITY.md](SECURITY.md): what Timmy may and may not do
- [DECISIONS.md](DECISIONS.md): why things are the way they are
- [docs/ipc.md](docs/ipc.md): how the app and the core talk
- [PROVENANCE.md](PROVENANCE.md) and [LICENSES.md](LICENSES.md): what came from where

## License

Timmy's own code is [MIT](LICENSE). The models and libraries it downloads have their own licenses, and some have limits: see [LICENSES.md](LICENSES.md).
