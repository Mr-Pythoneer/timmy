# CPU / GPU use and efficiency (2026-12-21)

Question from the user: Activity Monitor-style tools showed CPU and GPU at 70–80 %. How much is Timmy?

## What was measured

- **Per-process GPU time**, read from the IORegistry (`AGXDeviceUserClient` → `accumulatedGPUTime`), no sudo.
- **GPU load:** `IOAccelerator` "Device Utilization %".
- **CPU:** `ps` cputime of llama-server.
- **Prompt cache use:** the llama-server `timings` block (`prompt_n` computed vs `cache_n` reused), now recorded by `LlamaRouterBackend.gpu_stats()`.

| State | GPU (device) | llama-server CPU |
|---|---|---|
| During the router benchmark (hundreds of requests back to back) | 92–94 % | 14 % |
| Timmy idle, no model loaded | 22 % (all WindowServer = drawing the screen) | 0 |
| Model loaded, idle | 22 % | 0.2–0.4 % of one core |
| Answering one request | ~95 % for the seconds it generates | ~10 % of one core |

**Conclusion.**
- The 70–80 % the user saw came from my eval and benchmark runs, which keep the model busy back to back. The rest is other apps; at the time that was WindowServer 44 % CPU, VooV Meeting 43 %, Claude 28 % and Finder 24 %.
- In normal use Timmy runs the GPU flat out only for the seconds it is answering, and uses nothing in between.

## CPU settings (no change made)

- **What was compared:** the same 3 Timmy-sized requests under each setting.
  - Default (`--poll 50`, all cores): 20.9 tok/s, 1.5 CPU-s.
  - `--poll 0 -t 4`: 23.2 tok/s, 1.6 CPU-s.
  - `--poll 0 -t 2`: 22.6 tok/s, 1.7 CPU-s.
- **Result:** the differences are noise. llama.cpp's CPU use is already small with full Metal offload.

## Where GPU time was actually wasted: fixed

**Measurement.** For "what's my battery at?", 3 model calls computed 3,853 prompt tokens.
- The second call recomputed the whole ~2,100-token prompt.
- Opening the system-info drawer changed the tool list, which sits near the top of the prompt.
- Qwen3.5 is a hybrid (recurrent + attention) model, so llama.cpp can't rewind its cache to the point of change; it starts over.
- Replaying the captured requests showed `--checkpoint-min-step` 0/256/8192 made no difference.
- Once the prompt is stable, reuse is near-total (27 computed, 2,124 cached).

**Fixes.**
1. **Pre-open obvious drawers** before turn 1 (`agent/preopen.py`): battery, email, texting, calendar, maths, file search, named apps. This saves the `activate_skill` model call and the cache rebuild.
   - It runs through the normal audited activate path.
   - The patterns are deliberately narrow and unit-tested against chat phrases ("text book" ≠ texting).
2. **Stable tool order:** when tools are added mid-request they go at the end, not the front.

| Request | Before | After |
|---|---|---|
| "what's my battery at?" | 3 calls, 3,853 prompt tokens computed, 16.7 s GPU, 19.6 s total | 2 calls, 2,125 computed, 8.3 s GPU, 11.4 s total |
| "what's 15% of 84.20" | (model opened math itself: 3 calls) | 2 calls, 11.2 s GPU |

**Also fixed while measuring.** Dry runs now really perform AppleScript that the policy rates `osa.read_only`. Before, "check my email" in a dry run read nothing, contradicting the prompt's "reads are real".

## Not done (possible later)

- Shrinking the ~1,400-token tool schemas would cut the first call of each request. They are cached after that.
- Keeping the model loaded between requests is already the behaviour, with an idle unload timer.
