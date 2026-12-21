# Router eval set

`prompts.yaml` holds 195 made-up user messages (96 chat, 99 tool; 11 `ambiguous`), each labelled with the answer the router should give. r001–r140 are the Phase 1 set; r141–r195 were added in Phase 4 **before** the rules were tuned and serve as a held-out split.

- `route`: `chat` means the tiny chat model answers alone. `tool` means the agent model with tools must act or fetch something.
- `needs_vision`: answering needs a look at the screen or an attached image.
- `needs_browser`: answering needs a web search or a web page.
- `category`: chat is `greeting`, `smalltalk`, `knowledge`, `opinion`, `joke`, `advice` or `math`. Tool is `os_action`, `file_op`, `app_control`, `web_search`, `web_read`, `screen_question`, `image_question`, `messaging` (sends something outward, so it needs confirmation), `system_info` or `multi_step`. `ambiguous` is for follow-ups that need the previous turn; they carry a best-guess route and a `note`.
- `note`: why a label was chosen. Notes starting with `TRICKY` mark the deliberately hard cases (25 in Phase 1, 46 in total).

**Rule of thumb:** asks HOW = chat. Asks Timmy to DO something, or needs live or local info = tool.

- "how do I rename a file" is chat; "rename these files" is tool.
- "can you open Notes?" is tool: a question that really asks for an action.
- Anything that changes over time (scores, weather, prices, "latest version") is tool with `needs_browser: true`.
- "this" or "here" with nothing attached points at the screen, so it is tool with `needs_vision: true`.
- Facts only this Mac knows (battery, macOS version, file contents) are tool, even when phrased as trivia.

## Benchmarks

- `bench_router.py`: Phase 1, zero-shot classifier per candidate model (`docs/measurements/2026-12-20-router.*`).
- `bench_router_v2.py`: Phase 4. Rules only, classifier only (per prompt variant in `timmy_core/router/classifier.py`), and the router's combination, with error directions, the held-out split, a `min_confidence` sweep and (`--handoff`) the chat `[[DO]]` safety net. `--fake` runs without a model.
- `bench_compute.py` + `compute_set.yaml`: 44 mixed requests (22 chat, 22 tool) through `TimmySession`, router on vs tool-always: wall time, tokens, model calls, models loaded, budgeted RAM, answers side by side. The agent runs in dry run inside `~/timmy-sandbox/compute/ws`. Live it loads the chat **and** the 4B tool model; `--fake-backend` checks the plumbing without models.
