"""Render the test pages to PNG and record ground-truth boxes.

Each page in pages/*.html marks its targets with three attributes:

    data-target="unique_id"  data-kind="text|icon|positional"  data-instruction="Click ..."

This script opens every page in headless Chromium at exactly 1280x800 (device
scale factor 1, so 1 CSS px = 1 image px), saves screens/<page>.png, reads each
target's bounding box from the DOM, sanity-checks it, and writes targets.json.

Run (no network, no model):
    cd /Users/skyler/timmy/core && \
    PLAYWRIGHT_BROWSERS_PATH=$HOME/.timmy/ms-playwright \
    uv run --no-sync python ../eval/vision/render.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGES = HERE / "pages"
SCREENS = HERE / "screens"
OUT = HERE / "targets.json"
WIDTH, HEIGHT = 1280, 800
KINDS = {"text", "icon", "positional"}

# Runs inside the page: collect targets, their boxes, and an occlusion check
# (is the element itself what a click at the box center would hit?).
COLLECT_JS = """
() => [...document.querySelectorAll('[data-target]')].map(el => {
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  const hit = document.elementFromPoint(cx, cy);
  return {
    id: el.dataset.target,
    kind: el.dataset.kind,
    instruction: el.dataset.instruction,
    tag: el.tagName.toLowerCase(),
    bbox: [r.left, r.top, r.right, r.bottom],
    center_hits_target: !!hit && (hit === el || el.contains(hit)),
  };
})
"""


async def render() -> list[dict]:
    from playwright.async_api import async_playwright

    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path.home() / ".timmy" / "ms-playwright")

    SCREENS.mkdir(exist_ok=True)
    targets: list[dict] = []
    problems: list[str] = []
    seen: set[str] = set()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        ctx = await browser.new_context(viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
        # Belt and braces: the pages are self-contained, so refuse any network request.
        await ctx.route("**/*", lambda route: route.abort()
                        if not route.request.url.startswith(("file:", "data:")) else route.continue_())
        page = await ctx.new_page()
        for html in sorted(PAGES.glob("*.html")):
            name = html.stem
            await page.goto(html.as_uri())
            await page.wait_for_load_state("load")
            png = SCREENS / f"{name}.png"
            await page.screenshot(path=str(png), full_page=False)
            for t in await page.evaluate(COLLECT_JS):
                x0, y0, x1, y1 = (round(v, 1) for v in t["bbox"])
                where = f"{name}:{t['id']}"
                if t["id"] in seen:
                    problems.append(f"{where} duplicate id")
                seen.add(t["id"])
                if t["kind"] not in KINDS:
                    problems.append(f"{where} bad kind {t['kind']!r}")
                if not t["instruction"]:
                    problems.append(f"{where} missing instruction")
                if x1 - x0 < 4 or y1 - y0 < 4:
                    problems.append(f"{where} box too small {x0, y0, x1, y1}")
                if x0 < 0 or y0 < 0 or x1 > WIDTH or y1 > HEIGHT:
                    problems.append(f"{where} box outside the screen {x0, y0, x1, y1}")
                if not t["center_hits_target"]:
                    problems.append(f"{where} centre is covered by another element")
                targets.append({
                    "id": t["id"],
                    "page": name,
                    "png": f"screens/{name}.png",  # relative to eval/vision/
                    "instruction": t["instruction"],
                    "kind": t["kind"],
                    "bbox": [x0, y0, x1, y1],  # x0, y0, x1, y1 in image pixels
                    "img_w": WIDTH,
                    "img_h": HEIGHT,
                })
        await browser.close()

    if problems:
        print("Ground-truth problems:\n  " + "\n  ".join(problems), file=sys.stderr)
        raise SystemExit(1)
    OUT.write_text(json.dumps({"width": WIDTH, "height": HEIGHT, "targets": targets}, indent=1) + "\n")
    return targets


def main() -> None:
    targets = asyncio.run(render())
    by_kind: dict[str, int] = {}
    for t in targets:
        by_kind[t["kind"]] = by_kind.get(t["kind"], 0) + 1
    pages = sorted({t["page"] for t in targets})
    print(f"{len(targets)} targets on {len(pages)} pages -> {OUT}")
    print("by kind:", ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items())))


if __name__ == "__main__":
    main()
