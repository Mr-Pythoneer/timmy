# Phase 4 interface contract: router, chat persona, skill/MCP drawers, front door

This builds on the Phase 2 and 3 contracts.

**Spec acceptance:** "routing accuracy report on ≥ 100 labeled prompts, and a measurement showing average compute per request dropped versus 'always use the tool model'."

Also D-20: the router is switched on only if it reaches ≥ 90% accuracy with ≤ 3 tool→chat errors (the bad direction) on the labelled set. Otherwise it stays off, and everything goes to the tool model, which still answers chat fine.

## 1. Router (`core/src/timmy_core/router/`)

```python
@dataclass
class Route:
    route: Literal["chat", "tool"]
    categories: set[str]            # subset of {"os","files","ui","web","meta"}: feeds Agent(categories=…)
    needs_vision: bool
    needs_browser: bool
    confidence: float               # 0..1
    source: Literal["rules", "classifier", "default"]
    reason: str
    ms: float

class Router:
    def __init__(self, cfg, manager, backend): ...
    async def route(self, text: str, *, has_image: bool = False) -> Route
```

- **Rules first, at zero model cost** (`router/rules.py`):
  - Imperative "do" verbs (open, click, find, download, search, run, create, move, rename, delete, send, summarise this file, check my …, what's on my screen …) → tool.
  - Greetings, thanks, opinions, jokes, explanations, definitions, maths word problems with no data source, "how are you" → chat.
  - Questions about *this Mac's* live state (battery, disk, front app, files) → tool.
  - Anything mentioning a URL or a site → tool + web.
  - An attached image or "look at / what's on my screen" → tool + needs_vision.
  - Rules return a confidence. Only a confident rule (≥ 0.85) skips the classifier.
- **Classifier** (`router/classifier.py`): the chat role model (`lfm3-1.7b`) with JSON-schema constrained output `{"route","needs_vision","needs_browser","confidence"}`, temperature 0, thinking off.
  - Phase 1 measured about 71% with a zero-shot prompt (`eval/router/bench_router.py`). Improve it with a few-shot prompt of about 12 short labelled examples, deliberately including the tricky ones (rhetorical "can you…?", questions about Timmy itself, "what's 2+2" → chat, "how much space is left" → tool).
  - Measure each prompt variant and keep the best. The prompt must stay small: the chat model is also the persona.
- **Low confidence (< `router.min_confidence`, default 0.6) → tool.**
- **Categories:** reuse and improve `agent/prompt.pick_categories`, owned by the router module now; the loop keeps a fallback.
- **Logging:** every decision goes to `~/.timmy/logs/router.jsonl` (text hash + first 80 chars, route, source, reason, ms) and to the audit log as kind `route`.
- **Config:** `router.enabled` (currently false, D-20). When disabled, `route()` still runs the rules, for logging and categories, but always returns `tool`.

## 2. Chat path (`core/src/timmy_core/chat.py`)

- `async def chat_reply(cfg, manager, backend, text, history) -> ChatResult(text, handoff: bool)`.
- Persona: Timmy, funny but brief (`persona.style`). Max about 120 words. No tools.
- **Hand-off:** the system prompt tells the model that if the user actually wants something *done* on the Mac or web, it replies with exactly `[[DO]]`. The orchestrator then re-routes the request to the tool path. This catches router chat-mistakes at the cost of one tiny generation.
- Never claims to have done something.

## 3. Front door / orchestrator (`core/src/timmy_core/session.py`)

```python
class TimmySession:
    def __init__(self, cfg, *, broker, takeover_broker, on_event, workspace=None, dry_run=False): ...
    async def handle(self, text: str, *, modality: Literal["voice","text"]="text", image: Path | None = None) -> Reply
    async def stop(self)        # kill switch: cancel the running agent at the next await, close the browser
```

- `Reply(text, summary, route, final: FinalAnswer | None, spoken: bool)`.
- Modality rule (spec §12): voice → `spoken=True` (TTS happens in the voice phase); text → never spoken.
- Events stream through `on_event`: route, plan, tool_call, decision, confirm, tool_result, needs_user, final, chat_token (streamed chat), escalation.
- **Escalation plumbing:**
  - Off by default except retry-with-thinking, which already exists in the loop.
  - `router.escalation.local_big_model` (catalog name or null): if the agent stops with `loop`/`error`, or returns `not_verified` covering everything, the session retries once with that model when configured.
  - Cloud stays off and is not implemented beyond a stub that raises "disabled".
  - **Always emit an `escalation` event** so the user is told.

## 4. Skills and MCP drawers (`core/src/timmy_core/skills/`)

- **Discovery:** `<repo>/skills/*/SKILL.md` (built-ins) and `~/.timmy/skills/*/SKILL.md` (the user's).
  - Agent Skills format (https://agentskills.io/specification): YAML frontmatter with `name` (`[a-z0-9-]{1,64}`) and `description` (≤ 1024 chars); optional `license`, `compatibility`, `metadata`, `allowed-tools`. The body is Markdown instructions.
  - Timmy extension, under `metadata.timmy`:
    - `tools`: names of built-in tools made visible while the skill is active;
    - `python_tools`: dotted paths to Tool classes shipped inside the skill folder (`tools.py`);
    - `mcp`: `{command, args, env, tier_map: {tool_name: 0-3}, default_tier: 2}`.
- **Catalog in the system prompt:** one line per skill (`name: description`, truncated to about 100 chars), with a cap of about 250 tokens in total. Above that, only names appear, and `find_tools(query)` searches the descriptions.
- **Meta tools,** always offered by the loop:
  - `activate_skill(name)`: returns `<skill_content name="…">body</skill_content>` (untrusted=False for built-ins, True for user skills) and makes the skill's tools visible from the next turn. Visible tools stay capped at 10; skill tools replace the lowest-priority non-essential ones (reuse the loop's `_offer_more`).
  - `find_tools(query)`: searches the skill catalog and the hidden built-in tools by name and description; returns the top 5.
- **MCP:** on activation, start the server with `mcp` 2.4.0 (`stdio_client` + `ClientSession`; **verify the API in the installed package**). List its tools, wrap each as a Tool named `mcp__<skill>__<tool>`, and route every call through `Policy.decide`. The tier comes from `tier_map`, else `default_tier`; the policy may still raise it. Results are untrusted. The server stops when the agent run ends, or after `skills.mcp_idle_s` (default 120).
- **Starter skills** in `<repo>/skills/`, each with a real body (how and when to use, with examples):
  - `math` (ships `calc(expression)`: safe AST evaluator with + − × ÷ ** %, parentheses, round, sum, min, max, abs, decimals; Tier 0). This fixes the Phase 2 arithmetic failures.
  - `window-management`, `clipboard`, `notifications`, `shortcuts`, `system-info`, `file-search` (mdfind tips), `apple-notes`, `calendar`, `reminders`, `mail-read` (read-only AppleScript recipes; anything that sends stays Tier 3 by policy), `screen-control` (ui_tree first, then OCR, then look, then input_*), `web-research` (search → open → read → cite URLs), `downloads`, `notes-memory`.
  - `mcp-demo`: a tiny local MCP server written with the `mcp` package's FastMCP, offering `word_count(text)` and `reverse(text)`, to prove the MCP path end to end with no downloads.

## 5. IPC for the future Swift app (`core/src/timmy_core/ipc/`)

- **`timmy-core serve`:** listens on the Unix socket `~/.timmy/run/core.sock` (dir 0700, socket 0600, peer-uid check), newline-delimited JSON `{"v":1,…}`.
  - Requests: `{"id","method":"handle","params":{"text","modality","image?"}}`, `stop`, `status` (models loaded, RAM, router state), `confirm_reply {confirm_id, allow}`, `takeover_done {cancel?}`, `ping`.
  - Server pushes: `{"event": kind, "data": {…}, "req": id}` for every session event; confirmations as `{"event":"confirm","data":{confirm_id, plain, tier, require_click, source, timeout_s}}`, answered by `confirm_reply` (no answer within the timeout → deny).
- **Exits by itself** after 10 min with no client and no running request (spec). Models are unloaded by the manager.
- `IpcBroker` and `IpcTakeoverBroker` implement the Phase 2/3 broker protocols over the socket.
- **Document the protocol** in `docs/ipc.md`.
- **Test client:** `timmy-core client "<text>"` connects, prints events, and answers confirmations from the terminal.

## 6. Measurements (`eval/router/`)

- **Routing accuracy:** use the existing 140 labelled prompts (`eval/router/prompts.yaml`) plus ≥ 40 new ones, keeping 8+ ambiguous ones excluded from accuracy as before. Report:
  - rules-only coverage and accuracy;
  - classifier accuracy;
  - combined accuracy;
  - chat→tool and tool→chat errors;
  - latency.

  Write `docs/measurements/<date>-router-v2.{json,md}`.
- **Compute per request:** a fixed mixed set of ≥ 40 requests (realistic mix, about 50% chat), run (a) through `TimmySession` with the router on, and (b) with the router forced off (tool model always). Measure per request: wall time, prompt and completion tokens (from llama.cpp `timings`/`usage`), which models were loaded, peak RAM (the manager's budget numbers), and the answer.
  - The tool-path requests must use dry-run or sandbox-safe tasks only (`~/timmy-sandbox`).
  - Report the averages and the honest quality trade (did any chat answers get worse?).
  - Write `docs/measurements/<date>-compute.{json,md}`.
