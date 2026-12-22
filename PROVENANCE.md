# Where Timmy's ideas and code came from

Timmy's own code was written for this project. This page says which outside projects it runs, which ones it learned from, and what exactly was taken. [LICENSES.md](LICENSES.md) has the full license table.

There are three kinds of "using":

1. **Running it.** Timmy installs the project and calls it. Its license applies to it.
2. **Following a format or a documented method.** Timmy's code is its own, but it follows somebody's specification or guide.
3. **Taking an idea.** Nothing was copied. The credit is here because it is fair, not because a license asks for it.

How this list was made: from `DECISIONS.md`, `LICENSES.md` and a search through the comments in the code. That search found no file marked as copied or adapted from another project. It can't find copying that nobody wrote down.

## Projects Timmy runs

| Project | License | What it does in Timmy | Where |
|---|---|---|---|
| [llama.cpp](https://github.com/ggml-org/llama.cpp) | MIT | runs the language models, as the program `llama-server` | `core/src/timmy_core/models/llamacpp.py` |
| [whisper.cpp](https://github.com/ggml-org/whisper.cpp) | MIT | backup speech recognition for the command-line tools | `core/src/timmy_core/voice/stt.py` |
| [Silero VAD](https://github.com/snakers4/silero-vad) | MIT | cuts silence for whisper.cpp | `core/src/timmy_core/voice/stt.py` |
| [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) | MIT | speaks the answers | `core/src/timmy_core/voice/tts.py` |
| [espeak-ng](https://github.com/espeak-ng/espeak-ng) and phonemizer | GPL-3.0 family | turn words into sounds for Kokoro; they come along with kokoro-onnx | not called directly |
| [Playwright for Python](https://pypi.org/project/playwright/) | Apache-2.0 | drives Timmy's browser | `core/src/timmy_core/browser/session.py` |
| [trafilatura](https://pypi.org/project/trafilatura/) | Apache-2.0 | finds the main text of a web page | `core/src/timmy_core/browser/extract.py` |
| [MCP Python SDK](https://pypi.org/project/mcp/) | MIT | lets a skill bring tools from another program | `core/src/timmy_core/skills/mcp_bridge.py` |
| Apple frameworks | Apple's SDK terms | speech recognition, glass windows, calendar, screenshots | `app/Bridge`, `app/VoiceKit` |

## Models

| Model | Made by | License | Job |
|---|---|---|---|
| [Qwen3.5-4B](https://huggingface.co/Qwen/Qwen3.5-4B), GGUF files by [unsloth](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF) | Alibaba's Qwen team | Apache-2.0 | plans and picks tools |
| [LFM3-1.7B](https://huggingface.co/LiquidAI/LFM3-1.7B) | Liquid AI | LFM Open License v1.0 | small talk, router |
| [LFM3-VL-2B](https://huggingface.co/LiquidAI/LFM3-VL-2B) | Liquid AI | LFM Open License v1.0 | finds things in screenshots |
| [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) | hexgrad | Apache-2.0 | the voice |

The sampling numbers in `config/models.yaml` (temperature, top_p and so on) come from each model's card. The prompts in `eval/vision` follow the format that each vision model's maker documents; `eval/vision/README.md` names the sources.

> **Why "GGUF files by unsloth"?** Qwen published no GGUF version of this model (D-03). GGUF is the file format llama.cpp reads. Someone has to convert and shrink the original, and unsloth did.

## Formats and documented methods

| Source | What Timmy follows |
|---|---|
| [Agent Skills specification](https://agentskills.io/specification) | A skill is a folder with a `SKILL.md`. The keys under `metadata.timmy` are Timmy's own addition. |
| Model Context Protocol | How a skill's separate tool program talks to the core. |
| llama.cpp's server documentation | "Router mode": one server that loads and unloads several models. Timmy adds its own memory budget and idle timers, because llama.cpp can't see how much memory other apps use (D-02). |
| Playwright's documentation | Timmy reads a page as a list of numbered elements (`aria_snapshot`) and acts on a number (`get_by_ref`). |
| Apple's technote TN3127 and developer forum answers | A stable signature keeps permissions (D-15); how to show a window without taking the keyboard away from your app (D-09). |

## Ideas only

| Project | License | The idea | What Timmy does |
|---|---|---|---|
| Prowl, an older project by Timmy's author | MIT | The microphone must belong to a signed app, or macOS won't grant it. A Python program that always runs costs too much memory. | The app owns the microphone, and the core starts on demand (D-01, D-06). |
| [agent-browser](https://github.com/vercel-labs/agent-browser) (Vercel) | Apache-2.0 | Stream pictures of the browser to a viewer, and let a person take over. | The panel shows a live view. Timmy's messages use its own format, described in `docs/ipc.md` and `docs/phase7-contracts.md`. A takeover happens in the real browser window instead (D-36). |
| [browser-use](https://github.com/browser-use/browser-use) | MIT | How an agent can loop over a web page. | Considered and found too heavy (D-13). |
| [Playwright MCP](https://github.com/microsoft/playwright-mcp) (Microsoft) | Apache-2.0 | Give the model a text outline of the page, not a picture. | Same idea, with a shorter outline for a small model. Not installed (D-13). |
| [KeyboardShortcuts](https://github.com/sindresorhus/KeyboardShortcuts) | not checked | Read while choosing how to catch hotkeys (D-10). | Not used. Timmy has its own listener. |

Looked at and turned down: SearXNG (AGPL-3.0), because it asks the same search engines and so solves nothing (D-11), and MLX (MIT), which was slower for Timmy's kind of work (D-18).

## Copies inside this repo

Some code exists twice, on purpose:

- `app/VoiceKit/Sources/VoiceKit/Endpointer.swift` is a Swift version of `Endpointer` in `core/src/timmy_core/voice/stt.py`. Tests keep the two giving the same numbers.
- `app/VoiceKit/Sources/VoiceKit/FixTimes.swift` is a Swift version of `fix_times` in the same Python file.
- `core/src/timmy_core/perception/vision.py` repeats prompt code from `eval/vision`, so that the core doesn't depend on the test folder.

If you change one side, change the other.
