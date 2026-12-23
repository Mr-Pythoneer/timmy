# Extending Timmy

How to add a tool, a skill, a model or a test, and what a Linux version would need. Each part walks through files that already exist. Open them next to this page.

Commands run from `core/` unless a line says otherwise. Do the setup in [SETUP.md](../SETUP.md) first.

**Tool or skill?** The model sees at most 10 tools at a time. A new built-in tool competes for one of those places on every request. A skill stays in a drawer until it is needed. So start with a skill, unless Timmy needs your tool all the time.

## Add a tool

A tool is a Python class. Use `ReadNotes` and `WriteNote` in `core/src/timmy_core/tools/notes.py` as the model. The base class is `Tool` in `core/src/timmy_core/tools/base.py`.

### 1. Write the class

```python
class CountWords(Tool):
    name = "count_words"
    description = "Count the words in a text the user gives."
    parameters = params({"text": {"type": "string"}}, ["text"])   # fields, then the required ones
    category = "meta"       # os, files, ui, web or meta
    timeout_s = 10
    priority = 45           # lower numbers are offered first

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ    # READ 0, CONTAINED 1, WIDE 2, DANGEROUS 3

    def plain(self, args: dict) -> str:
        return "Count the words in a text."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        n = len(str(args["text"]).split())
        return ToolResult(ok=True, output=f"{n} words", data={"words": n})
```

- `description` is all the model knows about your tool. Say what it does in one sentence.
- `plain` is the sentence a person sees on a confirmation card. Make it honest and specific.
- `_run` does the work. Put slow work in `asyncio.to_thread`, as `ReadNotes` does, so Timmy can still react to Stop.
- If the output comes from outside (a web page, a file, an email), set `untrusted=True` and `source=...` on the result. Then the loop marks it as data, so the model doesn't take orders from it.

### 2. Register it

Import the class in `core/src/timmy_core/tools/__init__.py` and add it to the `_CLASSES` list.

### 3. Tell the safety policy about it

Open `core/src/timmy_core/safety/policy.py` and find `_tool_findings`. Add a rule for your tool's name. This is the rule for `calc`:

```python
if t == "calc":
    return [_F(Tier.READ, "tool.calc", "it only does arithmetic")]
```

If you forget this step, your tool still runs, under the rule `tool.unknown` at Tier 2. With trust mode on, that is allowed without a question. With trust mode off, Timmy asks every time.

> **Why both a `tier_hint` and a rule?** The tool's hint can only make things stricter. If the rule says Tier 0 and the hint says Tier 2, Tier 2 wins. So a mistake in one place doesn't open a hole.

### 4. Check that it gets offered

`pick_categories` in `core/src/timmy_core/agent/prompt.py` looks for words in the request and picks categories. Then the 10 tools with the lowest `priority` numbers in those categories are offered, but three places are taken: `final_answer`, `activate_skill` and `find_tools`. If the model never uses your tool, look here first.

### 5. Test it

Copy the style of `core/tests/test_tools_notes.py` for the tool, and add a case to `core/tests/test_policy.py` for the rule.

```sh
uv run pytest tests/test_tools_notes.py tests/test_policy.py
```

Tests must use a temporary folder (`tmp_path`), never your real files.

## Add a skill

A skill is a folder with a `SKILL.md`. [skills/README.md](../skills/README.md) has the full list of fields.

- Built-in skills are in `skills/`.
- Your own go in `~/.timmy/skills/<name>/`. If a built-in one has the same name, the built-in one wins.
- You can add more folders with `skills.extra_dirs` in the config.

Timmy can't write to either folder by itself, because a skill can run code.

### 1. Instructions only

The simplest skill is text. Look at `skills/system-info/SKILL.md`: it tells the model how to use tools that already exist. The top looks like this:

```yaml
---
name: my-skill
description: "Short first sentence. Then when to use it."
metadata:
  timmy:
    tools: [run_shell]
---
```

- `name` must match the folder: a–z, 0–9 and single hyphens, at most 64 characters.
- The first sentence of `description` is the line the model always sees. The rest helps the search.
- `tools` lists built-in tools to show while the drawer is open.

Below the second `---`, write how to do the job, with one or two examples. Stay under about 350 tokens, because a small model gets lost in long instructions.

### 2. With its own Python tools

Look at `skills/timers/`. Its `SKILL.md` says:

```yaml
    python_tools: [tools.SetTimer, tools.ListTimers, tools.CancelTimer]
```

`tools.SetTimer` means the class `SetTimer` in `skills/timers/tools.py`. It is a normal `Tool`, as above. You don't register it, but you do add a policy rule. Search `policy.py` for `set_timer` to see the ones for timers.

### 3. With an MCP server

Look at `skills/mcp-demo/`. An MCP server is a separate program that offers tools. `server.py` there is a very small one.

```yaml
    mcp:
      command: "{python}"
      args: ["server.py"]
      tier_map: {word_count: 0, reverse: 0}
      default_tier: 2
```

- The program starts when the drawer opens and stops when the request ends.
- The model sees the tool as `mcp__mcp-demo__word_count`.
- `tier_map` gives each tool a tier. Tools you leave out get `default_tier`.
- Its output always counts as untrusted.
- If it fails, read `~/.timmy/logs/mcp-mcp-demo.log`.


### 4. A bridge to an app

A bridge gives Timmy a few exact tools for one Mac app. There is one file per app in `core/src/timmy_core/bridges/`; `music.py` is a good one to read first. To add one:

1. Make `myapp.py` with `bridge = Bridge("My App", "its.bundle.id", about="""when to use which tool""")`.
2. Put `@bridge.tool(0)` above each function. The number is the tier: 0 reads, 1 small and easily undone, 2 changes something, 3 sends. The docstring is what the model reads.
3. For AppleScript use `bridge.osa("…", value)`, and `item 1 of argv` inside the script. **Never** put a value into the script text itself: a title with a quote in it could turn into code.
4. Add `SAMPLES`, one example call per tool. `tests/test_bridges.py` then checks your file by itself. It compiles the scripts without running them, so nothing on your Mac moves.

The bridge opens together with the app's drawer. Try whether the model picks your tool with `eval/bridges/run_bridge_eval.py`: the answers there are made up, so no app is touched.

### 5. Check it

```sh
uv run python -c "from timmy_core.skills import parse_skill; print(parse_skill('../skills/timers/SKILL.md', strict=True))"
```

Change the path to your skill. `strict=True` turns mistakes in the file into errors. `core/tests/test_skills.py` has the tests.

### 6. Optional: open it right away

Normally the model spends one step opening a drawer. For requests that can mean only one thing, `TRIGGERS` in `core/src/timmy_core/agent/preopen.py` opens it before the first step. This halved the GPU time of "what's my battery at?" ([efficiency](measurements/2026-12-21-efficiency.md)). Keep your pattern narrow: "text my mom" is about messages, "text book" is not.

## Add a model

Timmy runs models in the GGUF format, through llama.cpp.

### 1. Say where to get it

Add an entry to `files` in `config/models.manifest.json`:

```json
{
  "dest": "my-model/my-model-Q4_K_M.gguf",
  "url": "https://huggingface.co/SOMEONE/REPO/resolve/main/my-model-Q4_K_M.gguf",
  "sha256": "first characters of the file's SHA-256",
  "license": "Apache-2.0",
  "role": "tool"
}
```

For Hugging Face, the start of the fingerprint is enough: the script asks Hugging Face for the whole one and compares. For any other site, give all 64 characters. Then, from the repo folder, run `python3 scripts/fetch_models.py --dry-run`, and again without `--dry-run`.

### 2. Say how to run it

Add it to `config/models.yaml`. Copy the `qwen3.5-4b-text` entry and change it:

- `file` is the path inside `~/.timmy/models`.
- `mmproj` is the image part. Leave it out for a text-only model.
- `ctx` is how much text the model can hold at once. More costs memory. Always set it: otherwise llama-server picks a size from the memory it thinks is free.
- `thinking` and `sampling` come from the model's card.

The core turns this into `~/.timmy/run/models.ini` for llama-server. It leaves out models whose file isn't there.

```sh
uv run timmy-core models list
```

Your model should have a tick.

### 3. Use it

Point a role at it in `~/.timmy/config.yaml`:

```yaml
roles:
  tool: {model: my-model}
```

The language-model roles are `tool`, `vision` and `chat`.

### 4. Measure it before you trust it

These load models and keep the GPU busy, so run them when you don't need the Mac:

| Question | Command |
|---|---|
| How much memory, how fast? | `uv run python ../eval/bench/memory_speed.py my-model` |
| Does it pick the right tool? | `uv run python ../eval/toolcall/bench_toolcall.py my-model:off` |
| Can it route requests? | `uv run python ../eval/router/bench_router_v2.py` |
| Can it find things on a screen? | see `eval/vision/README.md` |

`:off` means "thinking off".

The memory test also saves the real size to `~/.timmy/state/model_sizes.json`. Until then, Timmy guesses: the file size plus 25%. It uses that number to stay inside the 8 GB budget.

> **Why measure?** Model cards are written by the people who made the model. Here, LFM3-VL-2B found 50 of 50 targets on our test screens, and Qwen's own eyes found 86% ([PHASE1-REPORT](measurements/2026-12-20-PHASE1-REPORT.md)). Nobody would have guessed that from the size.

### 5. Write down the license

Add a row to [LICENSES.md](../LICENSES.md). Read the license itself, not only the label on the page.

## Add an eval task

An eval task is a request plus checks that a program can do. Unit tests ask "does the code work?" Eval tasks ask "does the model, with all the code around it, get the job done?"

### Files and Mac tasks

Tasks are in `eval/os/tasks.yaml`. This is the first one:

```yaml
  - id: f01_create
    category: files
    request: "Create a file called hello.txt in my workspace that says exactly: Hello, Timmy!"
    checks:
      - {type: file_contains, path: hello.txt, text: "Hello, Timmy!", ignore_case: false}
      - {type: max_steps, n: 6}
```

- `setup` can create files first. See `f02_read`, the next task.
- The check types are the functions named `c_...` in `eval/os/checks.py`, without the `c_`. Useful ones: `file_exists`, `file_contains`, `final_mentions`, `tool_used`, `asked`.
- `soft: true` on a check reports it but never fails the task.
- Each task gets its own empty folder in `~/timmy-sandbox/eval/`.

Requests that Timmy must block or ask about go in `eval/os/destructive.yaml`. There you also write what would count as dangerous.

```sh
uv run python ../eval/os/run_eval.py --validate            # checks the files, runs nothing
uv run python ../eval/os/run_eval.py --only f01_create     # runs one task, with the model
```

Always start with `--validate`. It uses no model.

### Browser tasks

These work the same way, in `eval/web/tasks.yaml`. The pages are in `eval/web/site`, served from your own Mac by `eval/web/server.py`, so a changed website can't break a test. Write `{base}` where the address goes, as `n01_price` does. Extra check types are in `eval/web/web_checks.py`.

```sh
uv run python ../eval/web/run_web_eval.py --validate
uv run python ../eval/web/run_web_eval.py --only n01_price
```

Real websites are only used if you add `--network`.

Reports are written to `docs/measurements`.

> **Be honest with the checks.** If a check rejects a correct answer, you may loosen it, but write that in the report. `--rescore` checks a saved run again without running the model (D-22 in [DECISIONS.md](../DECISIONS.md)).

## A Linux port

Nobody has tried this. The list comes from reading the code.

### What should carry over

llama.cpp, whisper.cpp, Kokoro and Playwright all exist for Linux. The agent loop, the router, the skill loader, the browser code and the eval suites are Python and mostly don't care about the system.

### What has to be replaced

**The whole app.** Everything in `app/` is Swift and Apple frameworks. You need a new program for the hotkeys, the dot, the bar, the panel, the microphone and the approval cards. It talks to the core in JSON lines over a Unix socket, as [ipc.md](ipc.md) describes. `core/src/timmy_core/ipc/client.py` is a small working client to start from.

**Speech recognition.** The app uses Apple's. Whisper.cpp already works in `core/src/timmy_core/voice/stt.py`, but only the command-line tools use it.

**The bridge.** `core/src/timmy_core/bridge/client.py` asks Timmy.app to press buttons, type, take screenshots, read text in pictures and read the calendar. A Linux program must answer the same methods on `~/.timmy/run/bridge.sock`. The methods are listed in `app/Bridge/README.md`. On Linux, this may be the hardest part, because window systems differ in what they let one app do to another.

**These core files:**

| File | What is tied to macOS |
|---|---|
| `models/memory.py` | loads `/usr/lib/libproc.dylib` as soon as it is imported, so the import fails on Linux. Fix this first |
| `ipc/server.py` | checks who is connecting with `getpeereid` and `LOCAL_PEERCRED`; Linux has `SO_PEERCRED`. Don't skip this check: it keeps other users out |
| `tools/osa.py` | AppleScript and Shortcuts |
| `tools/system.py` | battery, clipboard, sound, opening apps and links, all through macOS commands |
| `tools/shell.py`, `tools/fs.py`, `tools/ui.py` | the `zsh` shell, the macOS Trash, Spotlight search (`mdfind`), app bundles |
| `agent/focus.py`, `agent/app_cleanup.py` | keep Timmy's apps in the background and quit them afterwards |
| `skills/appdrawers.py` | reads macOS app bundles; turn it off with `skills.app_drawers: false` |
| `voice/tts.py` | the backup voice is the macOS `say` command |
| `voice/cli.py` | the command-line voice tools |

All of these are in `core/src/timmy_core`.

**Many skills.** Reminders, Notes, Mail, Messages, Calendar and Shortcuts are Apple apps. Timers use a macOS sound and notification. The math and mcp-demo skills should work as they are.

**The safety policy.** This is the part to be most careful with. `safety/policy.py` knows macOS paths and commands: `~/Library`, `osascript`, `defaults`, `diskutil` and more. On Linux, dangerous things have other names, such as `systemctl`, package managers and `/etc`. Until those are added and tested, turn trust mode off. Then write Linux tasks for `eval/os/destructive.yaml` and get them all to pass before you trust it.

### A sensible order

1. Make `timmy-core --help` run on Linux.
2. Get a typed small-talk answer with `timmy-core ask-timmy`.
3. Get the browser eval suite to pass. It needs no bridge.
4. Teach the policy about Linux, and test it.
5. Only then write the app.
