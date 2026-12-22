# Licenses

Every model, program and library Timmy uses, with its license. Final version, 2026-12-21.

**How it was checked**

- **Python packages:** from the packages' own metadata in the installed environment (`core/.venv`), with versions from `core/uv.lock`.
- **Models:** license names from `config/models.manifest.json` and `config/models.yaml`. The web pages in the "Source" column were read on 2026-12-20 and 2026-12-21 and not again for this version.
- **Swift:** `app/Bridge/Package.swift`, `app/VoiceKit/Package.swift` and `app/SpeechCLI/Package.swift` name no outside packages, only Apple frameworks and each other.

**Status**

- **in use:** Timmy runs it with the default settings
- **backup:** only used if the normal one is missing, or by the command-line tools
- **tests only:** for tests and benchmarks
- **not used:** downloaded or tried, but no default setting uses it
- **idea only:** nothing installed or copied
- **rejected:** looked at and turned down

## Read this before you share Timmy

Using Timmy yourself is fine under all of these licenses. Sharing it needs more care:

1. **The voice brings GPL code.** `phonemizer` says GPL-3.0-or-later, and `espeakng-loader` contains the espeak-ng library, which is GPL-3.0. If you give someone a Timmy with these inside, the GPL's rules apply: for one, they must be able to get the source code.
2. **The Liquid AI models have a money limit.** Companies with $10 million or more in yearly revenue may not use them commercially. Keep their notice file with them.
3. **This repo has no license file of its own.** Until there is one, other people have no clear right to copy Timmy's own code.

This is a summary, not legal advice.

## Models

| Model | License | Job | Status | Source |
|---|---|---|---|---|
| Qwen3.5-4B, GGUF by unsloth | Apache-2.0 | plans and picks tools | **in use** | https://huggingface.co/unsloth/Qwen3.5-4B-GGUF |
| Qwen3.5-4B image part (`mmproj-F16.gguf`) | Apache-2.0 | the same model's eyes | not used | same |
| LFM3-1.7B (Liquid AI) | LFM Open License v1.0 (money limit, above) | small talk, router | **in use** | https://huggingface.co/LiquidAI/LFM3-1.7B |
| LFM3-VL-2B and its image part (Liquid AI) | LFM Open License v1.0 (money limit, above) | finds things in screenshots | **in use** | https://huggingface.co/LiquidAI/LFM3-VL-2B |
| Kokoro-82M, int8 file and voices | Apache-2.0 | the voice | **in use** | https://huggingface.co/hexgrad/Kokoro-82M |
| Kokoro-82M, fp16 file | Apache-2.0 | the voice, larger file | not used | same |
| Apple's English speech model | part of macOS | speech recognition | **in use** | https://developer.apple.com/documentation/speech/speechanalyzer |
| Whisper small.en, ggml file | MIT | speech recognition | backup | https://huggingface.co/ggerganov/whisper.cpp |
| Silero VAD v6.2.0, ggml file | MIT (one stray badge in its README says CC BY-NC; the LICENSE file says MIT) | finds silence for Whisper | backup | https://github.com/snakers4/silero-vad |
| Whisper base.en, ggml file | MIT | speech recognition | tests only | https://huggingface.co/ggerganov/whisper.cpp |
| Holo2-4B (H Company), GGUF by mradermacher | Apache-2.0 | finds things in screenshots | not used (kept as spare eyes) | https://huggingface.co/Hcompany/Holo2-4B |
| LFM3-Omni-2B (Liquid AI) | LFM Open License v1.0 (money limit, above) | text, image and sound | not used | https://huggingface.co/LiquidAI/LFM3-Omni-2B |
| Phonon-31m-en (Gradium) | Apache-2.0 (its 40M sibling is CC-BY-NC and was never downloaded) | another voice | not used | https://huggingface.co/gradium/phonon-31m-en |
| Qwen3.5-0.8B; Qwen3.5-4B for MLX | Apache-2.0 | lost the first comparison | rejected, deleted (D-23) | https://huggingface.co/Qwen/Qwen3.5-0.8B |
| Kyutai Pocket TTS | CC-BY-4.0, behind a sign-up | another voice | rejected, never downloaded | https://huggingface.co/kyutai/pocket-tts |
| Gemma 4 E2B | the card says Apache-2.0; the linked Google page was not read | small talk | rejected, never downloaded | https://huggingface.co/google/gemma-4-E2B-it |

## Programs

| Program | License | Job | Status | Source |
|---|---|---|---|---|
| llama.cpp (`llama-server` 1.1.1, Homebrew) | MIT | runs the language models | **in use** | https://github.com/ggml-org/llama.cpp |
| Chromium, installed by Playwright | BSD-style plus many others; not checked one by one | Timmy's browser | **in use** | https://www.chromium.org |
| FFmpeg, installed by Playwright next to Chromium | not checked | comes with the browser download | installed | https://ffmpeg.org |
| whisper.cpp (`whisper-server` 1.9.6, Homebrew) | MIT | runs Whisper | backup | https://github.com/ggml-org/whisper.cpp |
| macOS `say` | part of macOS | speaks if Kokoro is missing | backup | — |
| Apple frameworks: AppKit, ApplicationServices, AVFoundation, CoreMedia, EventKit, QuartzCore, ScreenCaptureKit, ServiceManagement, Speech, Vision | Apple's SDK terms; nothing of Apple's is passed on | the app | **in use** | — |
| uv | not checked | installs the Python packages | build tool | https://github.com/astral-sh/uv |

## Python packages Timmy asks for by name

"Group" is the place in `core/pyproject.toml`.

| Package | License | Group | Job | Status |
|---|---|---|---|---|
| httpx 0.29.0 | BSD-3-Clause | main | talks to llama-server | **in use** |
| mcp 2.4.0 | MIT | main (also listed in `tools`) | tools from other programs | **in use** |
| playwright 1.66.1 | Apache-2.0 | main (also listed in `browser`) | drives the browser | **in use** |
| psutil 7.2.2 | BSD-3-Clause | main | memory and processes | **in use** |
| pyyaml 6.0.5 | MIT | main | reads settings | **in use** |
| trafilatura 2.4.0 | Apache-2.0 | main (also listed in `browser`) | text of web pages | **in use** |
| kokoro-onnx 0.6.1 | MIT | `voice` | runs the Kokoro voice | **in use** |
| soundfile 0.14.0 | BSD-3-Clause; contains libsndfile, LGPL-2.1 | `voice` | reads sound files, for the backup voice and test clips | backup |
| pytest 9.2.0 | MIT | `dev` | tests | tests only |
| pytest-asyncio 1.5.0 | Apache-2.0 | `dev` | tests | tests only |
| mlx-lm 0.32.2 | MIT | `mlx` | the other way to run models (D-18) | tests only |
| mlx-vlm 0.8.5 | MIT | `mlx` | same | tests only |

Two packages are used directly but named in no group. They only arrive because another package needs them:

| Package | License | Comes with | Job | Status |
|---|---|---|---|---|
| numpy 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | kokoro-onnx | handles sound as numbers | **in use** |
| sounddevice 0.5.6 | MIT; contains PortAudio, MIT | mlx-audio, through mlx-vlm | plays the voice | **in use** |

## Indirect packages with stricter licenses

The other indirect packages report permissive licenses: MIT, BSD, Apache-2.0, ISC, PSF and similar. These are the exceptions.

| Package | License | Comes with | In a normal install? |
|---|---|---|---|
| phonemizer 3.6.0 | GPL-3.0-or-later | kokoro-onnx (`voice`) | yes |
| espeakng-loader 0.2.4 | names none; contains espeak-ng 1.52.0, GPL-3.0 | kokoro-onnx (`voice`) | yes |
| libsndfile, inside soundfile | LGPL-2.1 | soundfile (`voice`) | yes |
| certifi 2026.11.20 | MPL-2.0 | httpx and trafilatura (main) | yes |
| tqdm 4.70.2 | MPL-2.0 AND MIT | `mlx` | no |
| scipy 1.18.1 | BSD, but contains GCC runtime libraries: GPL-3.0 with an exception that allows use in any program | `mlx` | no |
| opencv-python 5.1.0.95 | Apache-2.0, but contains FFmpeg libraries; see its `LICENSE-3RD-PARTY.txt` | `mlx` | no |

- **MPL-2.0** only asks you to share changes to its own files. Timmy changes none.
- **numpy's** license file also lists GCC's Fortran library (GPL-3.0 with the same exception). On the test Mac that library is not in the installed package.
- **Non-commercial licenses:** a search through the license texts of all installed packages found none.

## Ideas only

[PROVENANCE.md](PROVENANCE.md) says what was learned from each.

| Project | License | Status | Source |
|---|---|---|---|
| Prowl (by Timmy's author) | MIT | idea only | not linked here |
| agent-browser (Vercel) | Apache-2.0 | idea only | https://github.com/vercel-labs/agent-browser |
| browser-use | MIT | idea only | https://github.com/browser-use/browser-use |
| Playwright MCP (Microsoft) | Apache-2.0 | idea only | https://github.com/microsoft/playwright-mcp |
| chrome-devtools-mcp | BSD-3-Clause | rejected, not needed | https://github.com/ChromeDevTools/chrome-devtools-mcp |
| readability-lxml | Apache-2.0 | rejected, trafilatura does the job | https://pypi.org/project/readability-lxml/ |
| SearXNG | AGPL-3.0 | rejected | https://github.com/searxng/searxng |

## Keeping this up to date

When you add a model or a package, add a row the same day. To see what a package says about itself, run this in `core/`:

```sh
uv run python -c "from importlib.metadata import metadata; m = metadata('httpx'); print(m['License-Expression'] or m['License'], m.get_all('Classifier'))"
```

Then open the license file inside the package too. `espeakng-loader` shows why: its metadata says nothing about a license.
