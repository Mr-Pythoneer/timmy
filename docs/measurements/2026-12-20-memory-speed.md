# Memory & speed — 2026-12-20

Measured on this Mac (M4 Air, 24 GB, macOS 26.7.3) by `eval/bench/memory_speed.py`. Thinking off.
**Real RAM** = llama.cpp's own allocations (GPU + host, incl. vision projector). *avail drop* = how much macOS 'available' memory fell (noisy: macOS also compresses other apps).

| config | real RAM | weights | KV + state | load | TTFT short | gen tok/s | prefill tok/s (≈3k prompt) | TTFT long | avail drop |
|---|---|---|---|---|---|---|---|---|---|
| qwen3.5-4b+vision@4k | 4.11 GB | 2.54 GB | 118 MiB | 4.43 s | 0.2 s | 18.2 | 228.35 | 16.454 s | 1.79 GB |
| qwen3.5-4b+vision@12k | 4.29 GB | 2.54 GB | 254 MiB | 6.43 s | 0.254 s | 20.3 | 188.55 | 19.872 s | 2.54 GB |
| qwen3.5-4b+vision@32k | 4.74 GB | 2.54 GB | 594 MiB | 4.53 s | 0.3 s | 18.6 | 151.05 | 25.883 s | 4.68 GB |
| qwen3.5-4b-text@12k | 3.44 GB | 2.54 GB | 254 MiB | 3.96 s | 0.302 s | 16.7 | 191.05 | 19.642 s | 2.27 GB |
| lfm3-1.7b@12k | 1.40 GB | 1.02 GB | 5 MiB | 3.12 s | 0.127 s | 47.6 | 470.45 | 7.967 s | 1.21 GB |
| qwen3.5-0.8b@4k | 0.78 GB | 0.49 GB | 45 MiB | 2.51 s | 0.067 s | 87.1 | 1333.05 | 2.904 s | 0.92 GB |
| lfm3-omni-2b-text@4k | 1.33 GB | 1.02 GB | 5 MiB | 46.18 s | 0.128 s | 56.1 | 566.35 | 6.716 s | 1.21 GB |
| lfm3-omni-2b+vision@4k | 2.15 GB | 1.02 GB | 5 MiB | 3.14 s | 0.118 s | 58.6 | 543.0 | 6.922 s | 1.98 GB |
| lfm3-vl-2b@4k | 1.88 GB | 1.02 GB | 5 MiB | 3.43 s | 0.1 s | 52.4 | 551.0 | 6.866 s | 1.7 GB |
| holo2-4b@4k | 3.88 GB | 2.32 GB | 306 MiB | 3.95 s | 0.332 s | 19.2 | 163.5 | 23.113 s | 2.77 GB |
| qwen3.5-4b-mlx@12k | 3.58 GB (footprint) | — | — | 5.64 s | 0.176 s | 26.7 | 0.0 | 13.244 s | 1.94 GB |

Thermal throttling seen after: none.
Low Power Mode: False.
