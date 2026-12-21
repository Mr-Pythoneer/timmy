# Phase 1 report: models, runtime and benchmarks (2026-12-20)

All numbers come from the measurement files in this folder. Nothing here is taken from a model card.

## Test conditions (read first)

- **Machine:** M4 MacBook Air, 24 GB, macOS 26.7.3. llama.cpp `llama-server` 1.1.1 (Homebrew build 12977) and mlx-vlm 0.8.5.
- **The Mac was busy.** Roblox, Zen, Zoom, Teams and Word were open throughout. The "available memory" figure sat at 3–6 GB, with about 9 GB in the compressor. Speeds on an idle Mac will be the same or better.
- **No thermal throttling** was seen in any run (`pmset -g therm`).
- **RAM figures** are llama.cpp's own memory breakdown (GPU used + host), not RSS. Model weights are memory-mapped, so RSS and footprint under-count them. See D-07.

## Recommended model per role

| Role | Recommendation | Why (measured) | RAM when loaded |
|---|---|---|---|
| **Tool / agent brain** | **Qwen3.5-4B Q4_K_M on llama.cpp**, thinking **off** by default | 94% on 39 tool-call cases, median 2.8 s per case. Thinking on scored 92% and was 2.7× slower. No leaked calls and no bad JSON. | 3.44 GB (text, 12K ctx) |
| **Eyes (screen grounding)** | **LFM3-VL-2B** *(changes your answer A; needs your OK)* | 50/50 targets hit, median 1 px from the centre, 3.9 s. Qwen's own vision got 43/50 at 11 s and failed every spreadsheet-grid target. | 1.88 GB |
| Backup eyes | Holo2-4B | 48/50 and the fastest (2.1 s), but twice the RAM of LFM3-VL | 3.88 GB |
| **Chat voice** | **LFM3-1.7B** | Only one of the three that was coherent *and* funny. Fastest (47 tok/s), smallest. | 1.40 GB |
| **Router** (talk vs. act) | **None yet.** Until one passes, everything goes to the tool model. | All three candidates scored 70–72%, below the 90% bar. Qwen answers plain chat fine without tools (no-tool cases 100%). | — |
| STT / TTS | Unchanged: Apple SpeechTranscriber, Kokoro `am_puck` | Benchmarked in the voice phase, not here | — |

**Worst case when everything is loaded:** Qwen text 3.44 + LFM3-VL 1.88 + LFM3-1.7B 1.40 = **6.7 GB**. That fits the 8 GB budget. `models_max` must go from 2 to 3.

The current default (Qwen with its own vision, 4.29 GB) is only about 0.8 GB less than Qwen text plus LFM3-VL (5.3 GB). The split gives you better and faster clicking for that 0.8 GB.

## Runtime: llama.cpp beats MLX for Timmy

| | llama.cpp | MLX (mlx-vlm server) |
|---|---|---|
| Tool-call accuracy (Qwen3.5-4B, thinking off) | 94% | 97% (2 cases' difference, within noise) |
| Median time per tool-call case | **2.8 s** | 7.8 s |
| Raw decode speed | 20 tok/s | 27 tok/s |
| First token on a 3K-token prompt | 19.9 s | 13.2 s |

MLX generates faster, but its server re-reads the whole system prompt and tool list on every request. It has no prompt-prefix cache in this setup. An agent loop resends the same long prefix every turn, so llama.cpp's cache wins by about 2.8×.

**Decision:** llama.cpp is the runtime. The MLX backend stays in the code but is not used.

## Detailed results

### Memory and speed (`2026-12-20-memory-speed.md`)

| Config | Real RAM | Decode tok/s | Prefill tok/s (~3K prompt) | Load |
|---|---|---|---|---|
| qwen3.5-4b + vision @12K | 4.29 GB | 20.3 | 189 | 6.4 s |
| qwen3.5-4b text @12K | 3.44 GB | 16.7 | — | — |
| qwen3.5-4b + vision @32K | 4.74 GB | 18.6 | 151 | — |
| lfm3-1.7b @12K | 1.40 GB | 47.6 | 470 | — |
| lfm3-vl-2b @4K | 1.88 GB | 52.4 | — | — |
| holo2-4b @4K | 3.88 GB | 19.2 | — | — |
| lfm3-omni-2b text @4K | 1.33 GB | 56.1 | — | 46 s (see anomalies) |
| qwen3.5-0.8b @4K | 0.78 GB | 87.1 | 1333 | — |

Qwen3.5 is a hybrid model, so its KV cache is tiny: about 204 MiB at 12K with q8. A 32K context costs only about 0.45 GB more. The cost of a long context is the first-token wait (26 s at 32K), not the memory.

### Tool calling (`2026-12-20-toolcall.md`, `2026-12-20-mlx-toolcall.md`)

| Config | Overall | Simple | Parallel | Sequential | No tool | Edge | s/case |
|---|---|---|---|---|---|---|---|
| qwen3.5-4b-text, thinking off | **94%** | 100 | 100 | 88 | 100 | 70 | 2.82 |
| qwen3.5-4b-text, thinking on | 92% | 92 | 100 | 88 | 100 | 80 | 7.72 |
| qwen3.5-4b, thinking off @MLX | 97% | 100 | 100 | 100 | 100 | 80 | 7.79 |
| lfm3-1.7b, thinking on | 87% | 83 | 100 | 75 | 100 | 80 | 3.47 |
| lfm3-1.7b, thinking off | 82% | 83 | 83 | 88 | 88 | 60 | 0.98 |
| qwen3.5-0.8b, thinking off | 59% | 46 | 83 | 50 | 62 | 70 | 0.83 |

- LFM3-1.7B sometimes reached for Linux commands and `sudo`. That is one more reason the tool role isn't given to a small model. (The `sudo` ban is enforced by the harness anyway.)
- **Checker corrections. Three of my automatic checks were too strict and were fixed after I read the failures.** The saved outputs were then re-scored with no model re-runs (`--rescore`):
  - s10 now also accepts `system_profiler SPPowerDataType`.
  - x05 now accepts any `ls … Downloads`.
  - s11 ("pause the music") now accepts AppleScript split over several lines.

  All three were valid answers that my regexes rejected.

### Screen grounding (`2026-12-20-vision.md`)

| Model | Hits | Text | Icon | Positional | Mean latency | Median distance from centre |
|---|---|---|---|---|---|---|
| lfm3-vl-2b | **100%** | 100 | 100 | 100 | 3.9 s | 1 px |
| holo2-4b | 96% | 95 | 100 | 90 | **2.1 s** | 3 px |
| lfm3-omni-2b | 88% | 100 | 80 | 80 | 4.0 s | 9 px |
| qwen3.5-4b | 86% | 85 | 90 | 80 | 11.0 s | 3 px |

- **Qwen scored 0 of 6 on the spreadsheet screen.** Some misses were real: it answered column D for "cell C4" and clicked the wrong sheet tab. Others landed 0.4–1.6 px outside the target box.
- **Caveat:** these are 8 clean rendered pages at 1280×800. LFM3-VL's perfect score probably means the test is too easy. Phase 4 (computer use) will retest on real, cluttered app screenshots before anything is locked in.

### Router and persona (`2026-12-20-router.md`)

| Model | Accuracy | Tricky (n=25) | Talked when it should act | Acted when it should talk | Median latency |
|---|---|---|---|---|---|
| lfm3-1.7b | 72% | 50% | **36** | 1 | 0.74 s |
| lfm3-omni-2b-text | 71% | 59% | 8 | 30 | 1.02 s |
| qwen3.5-0.8b | 70% | 45% | 35 | 5 | 0.77 s |

"Talked when it should act" is the bad error: Timmy chats instead of doing the task. No model is good enough to trust as a gatekeeper. Phase 2 will try a better router prompt with examples and re-measure. Until then, every request goes to the tool model.

**Persona** (the same "funny Timmy" system prompt for each):
- **LFM3-1.7B:** funny and on-topic ("How about 'Slowpoke'?", "Haha, I'm just taking my time to be *extra* helpful").
- **LFM3-Omni:** correct but flat ("Snaily, or maybe Wally?").
- **Qwen 0.8B:** tries hard but rambles nonsense ("The Mac menu bar is crying for help").

## Anomalies and open issues

1. **Occasional slow model load (46–68 s instead of 1–6 s).**
   - Seen twice, both times with LFM3-Omni, and not reproducible on demand.
   - The likely cause is memory pressure or a cold disk read while heavy apps are open.
   - Mitigations in place: the ready timeout is 120 s and every start time is logged in `~/.timmy/state/router_starts.jsonl`. The last 4 starts took 0.5–2.4 s.
2. **`--sleep-idle-seconds` does not free RAM** (llama.cpp issue #25570). Timmy unloads idle models itself.
3. **The Pocket TTS listening test was skipped.** The model is gated on Hugging Face, so you would have to accept its terms yourself. Kokoro remains the default voice.

## Proposed clean-up (needs your OK; nothing deleted yet)

These models lost their comparison and could be removed from `~/.timmy/models` to free about **3.4 GB**:
- `mlx/` qwen3.5-4b-4bit (2.9 GB): MLX lost the runtime comparison.
- `qwen3.5-0.8b` (0.5 GB): worst at everything.

Kept as backups or for later phases:
- `holo2-4b`: backup eyes.
- `lfm3-omni-2b`: audio input, for the voice phase.
- `whisper`: STT comparison in the voice phase.
- `tts`: voice phase.
