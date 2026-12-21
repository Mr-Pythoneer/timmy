# Licenses (v1, checked 2026-12-20; updated after the Phase 1 downloads)

Every model and library Timmy might use, with its license and where it was checked. Each one gets checked again on the day it is actually downloaded.

**Status values**
- **candidate:** may be downloaded in Phase 1, after you approve the download
- **planned:** we intend to use it
- **reference:** we only borrow ideas from it, not code
- **rejected:** we decided not to use it

## Models

| Component | License | Restrictions | Status | Checked at |
|---|---|---|---|---|
| Qwen3.5-4B / 0.8B (Qwen) | Apache-2.0 | Keep the attribution | candidate | https://huggingface.co/Qwen/Qwen3.5-4B/blob/main/LICENSE |
| unsloth GGUF conversions of Qwen3.5 | Apache-2.0 (inherited) | — | candidate | https://huggingface.co/unsloth/Qwen3.5-4B-GGUF |
| LFM3-1.7B, LFM3-VL-2B, LFM3-Omni-2B (Liquid AI) | LFM Open License v1.0 | Commercial use only for entities under $10M revenue a year; keep the NOTICE. Fine for personal use. | candidate | https://huggingface.co/LiquidAI/LFM3-1.7B |
| Holo2-4B (H Company) | Apache-2.0 | The 30B sibling is research-only, so not relevant here | candidate | https://huggingface.co/Hcompany/Holo2-4B |
| Kokoro-82M | Apache-2.0 | — | **in use** (TTS, D-07; measured 2026-12-21) | https://huggingface.co/hexgrad/Kokoro-82M |
| Kyutai Pocket TTS | CC-BY-4.0, gated | Attribution required. You accept the gate terms yourself. | not downloaded (gated; skipped in Phase 1) | https://huggingface.co/kyutai/pocket-tts |
| Gradium Phonon-31m-en | Apache-2.0 | Its 40M multilingual sibling is CC-BY-NC | candidate (listening test) | https://huggingface.co/gradium/phonon-31m-en |
| Whisper ggml models (`ggerganov/whisper.cpp`) | MIT | — | **in use** (STT fallback, small.en) | https://huggingface.co/ggerganov/whisper.cpp |
| Silero VAD v6 | MIT | One stray README badge says CC BY-NC; the LICENSE file says MIT | **in use** (inside whisper-server) | https://github.com/snakers4/silero-vad |
| Gemma 4 E2B | Card says Apache-2.0 (linked Google page not read) | — | rejected (size) | https://huggingface.co/google/gemma-4-E2B-it |

## Runtimes and libraries

| Component | License | Notes | Status | Checked at |
|---|---|---|---|---|
| llama.cpp (llama-server) | MIT | Homebrew 1.1.1, build 12977 | chosen runtime (D-18) | https://github.com/ggml-org/llama.cpp |
| whisper.cpp | MIT | Homebrew formula `whisper.cpp` | **in use** (whisper-server) | https://github.com/ggml-org/whisper.cpp |
| mlx 0.33.0 / mlx-lm 0.32.2 / mlx-vlm 0.8.5 / mlx-audio | MIT (verified from installed package metadata) | Lost the runtime A/B (D-18) | benchmark only | https://github.com/Blaizzy/mlx-audio |
| kokoro-onnx 0.6.1 | MIT | Pulls in onnxruntime, phonemizer and espeakng-loader | **in use** | https://github.com/thewh1teagle/kokoro-onnx |
| espeak-ng (bundled by espeakng-loader, which declares no license; used through phonemizer 3.6.0, GPL-3.0-or-later) | **GPL-3.0** | Fine for private use. Redistributing Timmy would carry GPL obligations. | **in use** (indirect) | https://github.com/espeak-ng/espeak-ng |
| Playwright for Python 1.66.1 | Apache-2.0 | Chromium is downloaded separately (about 281 MB) | planned | https://pypi.org/project/playwright/ |
| mcp (Python SDK) 2.4.0 | MIT | — | planned | https://pypi.org/pypi/mcp/json |
| trafilatura 2.4.0 | Apache-2.0 | — | planned | https://pypi.org/pypi/trafilatura/json |
| readability-lxml 0.9 | Apache-2.0 | Needs Python < 3.15 | candidate | https://pypi.org/pypi/readability-lxml/json |
| agent-browser (Vercel) | Apache-2.0 | Stream protocol design copied as a pattern | reference | https://github.com/vercel-labs/agent-browser |
| playwright-mcp (Microsoft) | Apache-2.0 | Optional skill | candidate | https://github.com/microsoft/playwright-mcp |
| chrome-devtools-mcp | BSD-3-Clause | Optional skill, `--no-usage-statistics` | candidate | https://github.com/ChromeDevTools/chrome-devtools-mcp |
| Prowl (your project) | MIT | STT and permission lessons; credited in PROVENANCE.md | reference | `~/prowl/LICENSE` |
| SearXNG | AGPL-3.0 | — | rejected | https://github.com/searxng/searxng |
| browser-use | MIT | Ideas only | reference | https://github.com/browser-use/browser-use |
| Apple frameworks (SwiftUI, AppKit, Speech, Vision, ScreenCaptureKit, AVFoundation) | Apple SDK terms | System frameworks, nothing redistributed. No Apple trademarks or assets copied. | planned | — |

## Added in Phase 5 (checked 2026-12-21)

| Thing | License | Notes | Status | Source |
|---|---|---|---|---|
| Apple Speech framework (SpeechAnalyzer / SpeechTranscriber) | macOS system framework (Apple SDK agreement) | On-device; model already installed by macOS; nothing redistributed | **in use** (default STT, app/SpeechCLI) | https://developer.apple.com/documentation/speech/speechanalyzer |
| python-sounddevice 0.5.6 | MIT | Wraps PortAudio | **in use** (CLI mic/speaker) | https://github.com/spatialaudio/python-sounddevice |
| PortAudio (bundled in sounddevice wheel) | MIT | — | **in use** | https://www.portaudio.com/license.html |
| python-soundfile 0.14.0 | BSD-3-Clause | Bundles libsndfile (LGPL-2.1, dynamically linked) | **in use** (reading test clips) | https://github.com/bastibe/python-soundfile |
| macOS `say` voices | macOS system | Fallback TTS only; output not redistributed | fallback | — |
