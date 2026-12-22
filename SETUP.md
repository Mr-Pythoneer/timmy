# Setting up Timmy

These steps take you from a clean Mac to a working Timmy.

**What was tested.** Timmy was built and run on one Mac: an M4 MacBook Air, 24 GB of memory, macOS 26.7.3, Xcode 26.6. Nobody has followed this page on a clean Mac yet. Steps that are only read from the code, or known to have a problem, say so. The list at the end collects them.

Run every command from the repo folder, `~/timmy`, unless a step says otherwise.

## 1. What you need

- **A Mac with an Apple chip.** The build scripts only build for arm64.
- **macOS 26.** The app uses Apple's `SpeechAnalyzer`, which starts there. Stay on macOS 26 for now: see D-16 in [DECISIONS.md](DECISIONS.md).
- **About 6 GB of disk for the models.** The browser adds about 0.6 GB (379 MB for Chromium and 210 MB for its headless twin on the test Mac).
- **An Apple ID**, to get a free signing certificate.

Memory: Timmy lets its models use up to 8 GB and keeps 1.5 GB free for everything else (`resources` in `config/timmy.example.yaml`). All three models and the voice together measured 5.7 GB ([soak-full](docs/measurements/2026-12-22-soak-full.json)). Macs with less than 24 GB were not tested.

## 2. Tools

1. Install **Xcode** from the App Store and open it once, so it can finish installing. You need Swift 6 and the macOS 26 SDK.
2. Install **Homebrew** from https://brew.sh.
3. Install these:

```sh
brew install uv llama.cpp
```

- **uv** installs Python packages and picks the right Python. Timmy needs Python 3.13 (`requires-python` in `core/pyproject.toml`), and uv can fetch it.
- **llama.cpp** provides `llama-server`, the program that runs the language models. The test Mac has version 1.1.1.

Optional: `brew install whisper.cpp`. Only the command-line voice tools use it, as a backup. Timmy.app doesn't need it.

> **Why Python 3.13 and not the newest?** The voice package, kokoro-onnx, needs a Python older than 3.14.

## 3. Get the code

Put the repo at `~/timmy`. The app looks for the core in `~/timmy/core`. If you keep it somewhere else, change it later in Timmy's Settings, under **Core folder › Choose…**.

```sh
git clone https://github.com/Mr-Pythoneer/timmy.git ~/timmy
```

## 4. The core

```sh
uv sync --project core
uv run --project core timmy-core --help
```

The last line should print a list of commands. The voice packages come along, because the app needs them at start.

**Not tested:** these lines on a Mac that never had Timmy. On the test Mac, `uv` found that everything they need was already there.

## 5. The browser

Timmy uses its own copy of Chromium. It never touches your Chrome, Safari or Firefox.

```sh
PLAYWRIGHT_BROWSERS_PATH="$HOME/.timmy/ms-playwright" uv run --project core playwright install chromium
```

> **Why the long first part?** Playwright normally puts browsers in `~/Library/Caches`. Timmy looks in `~/.timmy/ms-playwright`, so that all of its data sits in one folder. Without that part, Timmy says its Chromium isn't installed.

## 6. The models

See what would be downloaded, then download it:

```sh
python3 scripts/fetch_models.py --dry-run
python3 scripts/fetch_models.py
```

The files go to `~/.timmy/models`. The script checks each file's size and SHA-256 fingerprint, and it can continue a download that was cut off. What it fetched is written to `~/.timmy/models/MANIFEST.lock.json`.

These are the files Timmy uses with the default settings. Sizes are from that lock file on the test Mac.

| File in `~/.timmy/models` | Size | Job |
|---|---|---|
| `qwen3.5-4b/Qwen3.5-4B-Q4_K_M.gguf` | 2.74 GB | the brain: plans and picks tools |
| `lfm3-1.7b/LFM3-1.7B-Q4_K_M.gguf` | 1.10 GB | small talk, and helping the router |
| `lfm3-vl-2b/LFM3-VL-2B-Q4_K_M.gguf` | 1.10 GB | the eyes: finds things in screenshots |
| `lfm3-vl-2b/mmproj-LFM3-VL-2B-Q8_0.gguf` | 0.20 GB | the eyes' image part |
| `tts/kokoro/kokoro-v1.0.int8.onnx` | 0.11 GB | Timmy's voice |
| `tts/kokoro/voices-v1.0.bin` | 0.03 GB | the choice of voices |

Together that is 5.29 GB.

`python3 scripts/fetch_models.py --all` also gets the backups and the models that lost a comparison. You don't need them unless you want to run the benchmarks:

| File in `~/.timmy/models` | Size | Why it's on the list |
|---|---|---|
| `holo2-4b/Holo2-4B.Q4_K_M.gguf` | 2.72 GB | backup eyes |
| `holo2-4b/mmproj-Holo2-4B-Q8_0.gguf` | 0.45 GB | backup eyes, image part |
| `qwen3.5-4b/mmproj-F16.gguf` | 0.67 GB | the brain's own eyes, not used |
| `whisper/ggml-small.en-q5_1.bin` | 0.19 GB | backup speech recognition, command line only |
| `whisper/ggml-base.en-q5_1.bin` | 0.06 GB | lost the speech test |
| `whisper/ggml-silero-v6.2.0.bin` | under 0.01 GB | finds silence for the backup |
| `tts/kokoro/kokoro-v1.0.fp16.onnx` | 0.16 GB | a larger version of the voice |
| `tts/phonon-31m-en/` | 0.12 GB | another voice, tried and not used |

With `--all` you will also see `SKIP local copy, source missing` for `lfm3-omni-2b`. Those files come from an external disk that only the test Mac has. Timmy doesn't use them.

Check the result with `uv run --project core timmy-core models list`. A tick means the file is there.

**Speech recognition** has no file in this list. It uses Apple's own English model, which is part of macOS. If Timmy says the en-US model is missing, turn on Dictation for English in System Settings › Keyboard. Timmy never downloads it for you.

## 7. A signing identity

The build script signs the app. It needs a certificate called "Apple Development":

1. Open Xcode › Settings › Accounts and add your Apple ID.
2. Choose Manage Certificates, press +, and pick Apple Development.
3. Check it: `security find-identity -v -p codesigning` should list one.

These Xcode menu names were not checked for this page. A free Apple ID should be enough, but that was not tested.

If you have more than one certificate, the script takes the first. To choose, set `TIMMY_SIGN_IDENTITY` to the certificate's name or its long hex number.

> **Why does it matter so much?** macOS remembers each permission for "the app with this name, signed by this certificate". Rebuild with the same certificate and Timmy keeps its permissions. Use another certificate, or none, and macOS sees a stranger: you have to grant everything again. So pick one certificate and keep it. Don't change the bundle id, `io.github.mrpythoneer.timmy`, either.

## 8. Build and install the app

```sh
app/Bridge/install.sh
```

This builds Timmy, signs it, copies it to `~/Applications/Timmy.app` and opens it. If an older Timmy is running, it is asked to quit first. It never needs `sudo`.

Useful variations:

- `app/Bridge/build.sh` only builds. The result is `app/Bridge/build/Timmy.app`.
- `app/Bridge/install.sh --no-build` installs what you built before.
- `app/Bridge/install.sh --no-open` installs without starting it.

A welcome window opens the first time. It lists the permissions, the parts from steps 2 to 6 (with a ✕ and the step number if one is missing), the hotkeys and the "Start Timmy when I log in" box, which is on by default.

## 9. Permissions

Open them from the welcome window, or in System Settings › Privacy & Security. If Timmy isn't in a list, press + and choose `~/Applications/Timmy.app`.

| Permission | What Timmy does with it | When it asks | Without it |
|---|---|---|---|
| Accessibility | reads and presses buttons in apps, types and clicks | you turn it on | Timmy can't work inside app windows |
| Input Monitoring | hears its hotkeys; it only listens for its own keys | you turn it on | the hotkeys don't work |
| Screen Recording | takes a screenshot when a task needs one | you turn it on | Timmy can't look at the screen |
| Microphone | hears your request; the sound is never saved | first time you press the voice key | no voice requests |
| Calendars | reads your events when you ask | first calendar question | no calendar answers |
| Automation | runs AppleScript in one app, such as Reminders | once for each app | that app can't be scripted |

- Screen Recording and Input Monitoring start to work only in a freshly started Timmy. The welcome window shows a **Restart Timmy** button when you have turned one on.
- macOS shows each question once. If you said no, change it in System Settings.
- macOS may ask about Screen Recording again from time to time.
- If a permission is on but Timmy says it isn't, remove Timmy from the list with −, then add it again.
- You can say no to any of these. Only the tasks that need it stop working.

> **Why does the app hold them, and not the Python core?** macOS gives permissions to signed apps. The core has no permissions of its own to lose; it asks Timmy.app through a private socket that only your user can open.

## 10. Hotkeys

| Keys | What they do |
|---|---|
| Cmd+F4 | talk; press again to send, Esc to throw it away. While Timmy is speaking, it interrupts |
| Command, twice | type a request |
| Ctrl+Option+Esc | stop everything |

While Timmy runs, Cmd+F4 belongs to Timmy in every app.

**Change the voice key** in Timmy's Settings: Cmd+F4, Ctrl+Option+Space or Cmd+F5.

**Change any key** in `~/.timmy/config.yaml`. Create the file if it isn't there, and write only what you want to change:

```yaml
hotkeys:
  voice: ctrl+opt+space
  text: double_tap_cmd
  window_ms: 350        # time allowed between the two taps, 100 to 1500
  stop: ctrl+opt+escape
```

Write modifiers (`cmd`, `ctrl`, `opt`, `shift`, `fn`) and one key, joined with `+`. A key set in the Settings window wins over the file. A line Timmy can't read is skipped, and the default is used.

### F-keys

On many Macs the top row changes brightness and volume. Then you have to press **fn+Cmd+F4**. To avoid that, turn on "Use F1, F2, etc. keys as standard function keys" in System Settings › Keyboard › Keyboard Shortcuts › Function Keys. The welcome window tells you which way your Mac is set.

### Cmd+F5 and VoiceOver

macOS uses **Cmd+F5** to turn VoiceOver, the screen reader, on and off. The default key is Cmd+F4, so there is no clash. If you choose Cmd+F5 for Timmy, both things happen at once. In that case, turn off the VoiceOver shortcut in System Settings › Keyboard › Keyboard Shortcuts › Accessibility. If you use VoiceOver, keep Cmd+F4.

## 11. Check that it works

1. Tap Command twice, type `what's 2 plus 2`, press Return. An answer means the core, the models and the app all work.
2. Press Cmd+F4 and say "what's my battery at?" An answer you can hear means the microphone and the voice work.

If something fails, right-click the dot and choose **Open Logs**. The files are in `~/.timmy/logs`:

| File | Look here when |
|---|---|
| `app.log` | hotkeys, microphone or permissions fail |
| `core.log` | the core doesn't start. `No module named …` means step 4 was skipped |
| `llama-server.log` | a model doesn't load |

## 12. Settings

Defaults are in `config/timmy.example.yaml`, with comments. Your own file is `~/.timmy/config.yaml`; it is laid over the defaults, so keep it short. Restart the core after a change: quit Timmy and open it again.

### Default apps

Right-click the dot, then **Settings… › Default apps**. You choose there:

- **Calendar:** Apple Calendar, or Ledger (a calendar app by Timmy's author) if it is installed. With Ledger, Timmy also knows your classes and homework. In Ledger's settings, the Ledger calendar under **For Other Apps** must be on. New events still go into Apple Calendar, which Ledger shows too.
- **"Tell Claude …":** a new chat, a Claude Code session or a Cowork session in the Claude app. Timmy fills in the message. You press Return there to send it.
- **Links, notes, email, to-do list, messages and music:** another app instead of the Mac's own. Timmy works those through their buttons and menus, which is slower and goes wrong more often.
- **Your own names:** "homework site" can mean a link and "my game" an app. Then say "open my homework site".

A change counts from the next request. The choices are in `~/.timmy/defaults.json`.

### Everything else

Voice requests get a spoken answer and typed ones don't. That is a rule, not a setting. `modality.always_silent: true` turns speech off completely.

## 13. How web search works

Timmy has no search account and no API key. It searches the way you would: it opens DuckDuckGo's simple page in its own browser and reads the results.

- It waits at least 5 seconds between searches.
- It doesn't automate Google or Bing. Their rules forbid it.
- If a page shows a CAPTCHA or a login, Timmy stops and hands the browser to you.
- DuckDuckGo's rules don't clearly allow or forbid this. D-11 in [DECISIONS.md](DECISIONS.md) calls it "grey rather than explicitly allowed". Use it like a person would, not for bulk searching.

What you search for goes to DuckDuckGo, and the sites Timmy opens see a visit, as with any browser. The models run on the Mac and send nothing anywhere.

## 14. Where your data lives

| Place | What is in it |
|---|---|
| `~/.timmy/config.yaml` | your settings |
| `~/.timmy/defaults.json` | your default apps and names, written by the Settings window |
| `~/.timmy/models` | the models |
| `~/.timmy/browser` | Timmy's browser profile, with any site you signed in to |
| `~/.timmy/ms-playwright` | Chromium |
| `~/.timmy/app-drawers` | generated notes about your installed apps |
| `~/.timmy/skills` | skills you add yourself |
| `~/.timmy/audit` | the audit log: what was asked, decided and done |
| `~/.timmy/logs` | log files |
| `~/.timmy/state` | chat history, timers, "always allow" answers |
| `~/.timmy/quarantine` | copies of files, kept so a change can be undone |
| `~/.timmy/notes.md` | Timmy's notebook |
| `~/timmy-workspace` | files Timmy makes for you |
| `~/timmy-sandbox` | test files, only if you run the test suites |

The app keeps its own small settings (voice key, window places) in macOS under `io.github.mrpythoneer.timmy`.

## 15. Uninstall

These steps are read from the code. They have not been run as a whole.

1. In Timmy's Settings, turn off "Start Timmy when I log in".
2. Right-click the dot and choose **Quit Timmy**.
3. Look in `~/timmy-workspace` and `~/.timmy/quarantine` and save anything you want to keep.
4. Move these to the Trash in Finder (Go › Go to Folder…): `~/Applications/Timmy.app`, `~/.timmy`, `~/timmy`, and if you like `~/timmy-workspace` and `~/timmy-sandbox`.
5. Forget the app's settings: `defaults delete io.github.mrpythoneer.timmy`
6. In System Settings › Privacy & Security, remove Timmy from each list with −.
7. If nothing else needs them: `brew uninstall llama.cpp uv`

Everything is gone after you empty the Trash. The models and the browser logins can't be recovered then.

## What was not tested

- The whole page, on a clean Mac.
- Step 4 in a fresh environment.
- Steps 5 and 6 from zero. The files are there on the test Mac and match the lock file.
- A free Apple ID, and the Xcode menu names in step 7.
- Macs with less than 24 GB of memory, or another chip than the M4.
- The uninstall steps.
