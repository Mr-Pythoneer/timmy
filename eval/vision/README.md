# Can Timmy find the button?

Before Timmy can click anything on your Mac, it has to look at a screenshot and
work out *where* the thing is. This folder tests that one skill on its own.

## What we measure

We show each vision model a screenshot plus an instruction like
"Click the trash icon". The model answers with a point. If the point lands
inside the real button, that's a **hit**. We also time each answer and measure
how far (in pixels) a wrong guess was from the middle of the target.

There are 8 made-up screens (settings, a toolbar, a sign-up form, a file list, a
dialog, a news site, a dark music player and a spreadsheet) with 50 targets.
The screens are plain HTML pages, so we know where every button really is: a
browser draws each page at 1280×800 and tells us each target's exact box.

## The three kinds of target

| Kind | Example | Why it's in the test |
|---|---|---|
| `text` (20) | "Click the Save button" | The word "Save" is written on it. Even a text reader (OCR) could find it. |
| `icon` (20) | "Click the trash icon" | No words at all, only a little picture. The model has to know what a trash can looks like. |
| `positional` (10) | "Click the checkbox on the third file row" | The target looks the same as its neighbours. The model has to count or read the layout. |

**Why icons matter most:** real apps are full of buttons with no words on them
(share, settings gear, play, the red close dot). An agent that can only read
text gets stuck on exactly these. They are also small: the median icon box here
is about 32×32 pixels, a third of the size of a typical text button, so a guess
has to be precise. A model that scores well on `text` but badly on `icon` would
need help from OCR or the accessibility tree to be useful.

## Each model speaks its own "coordinate language"

All four models answer on a 0 to 1000 scale (0 is the left/top edge, 1000 is the
right/bottom edge), but they wrap it differently:

| Model | Prompt from | Answer looks like |
|---|---|---|
| holo2-4b | H Company cookbook | `{"x": 712, "y": 455}` |
| lfm3-vl-2b | Liquid AI docs (pointing) | `[{"point_2d": [712, 455], "label": "save"}]` |
| qwen3.5-4b | designed (card has none), Qwen3-VL style | `[{"point_2d": [712, 455], "label": "save"}]` |
| lfm3-omni-2b | designed (card has none), LFM3-VL style | `[{"point_2d": [712, 455], "label": "save"}]` |

The parser also accepts boxes (it clicks the centre), `Click(x, y)`, `<point>`
tags, fractions like 0.42 and plain pixels, and it ignores `<think>` blocks.

## Files

- `pages/*.html`: the test screens. Each target has `data-target`, `data-kind`, `data-instruction`.
- `render.py`: draws the pages and writes `screens/*.png` and `targets.json`.
- `bench_vision.py`: prompts, parser, scoring, and `run()`.
- `results/`: output JSON and a Markdown table.

## Running it

```bash
cd /Users/skyler/timmy/core
# 1. redraw the screens (only after editing pages/)
PLAYWRIGHT_BROWSERS_PATH=$HOME/.timmy/ms-playwright uv run --no-sync python ../eval/vision/render.py
# 2. prove the parser and scoring work, with fake answers (no model needed)
uv run --no-sync python ../eval/vision/bench_vision.py --fake
# 3. the real thing, against a running llama-server (loads models!)
uv run --no-sync python ../eval/vision/bench_vision.py --live http://127.0.0.1:8080/v1 --models holo2-4b
```

From Python, pass your own `chat_fn(model, messages) -> (text, seconds)`:

```python
import asyncio, sys; sys.path.insert(0, "/Users/skyler/timmy/eval/vision")
import bench_vision as bv
report = asyncio.run(bv.run(my_chat_fn, ["holo2-4b", "lfm3-vl-2b"], "results/run1.json"))
```

`bv.request_params(model)` returns each card's sampling settings and the switch
that turns thinking off, ready to merge into the request body.
