"""The `look` tool: ask Timmy's eyes (the vision model) about the screen or an image.

    look(question, path?, mode?="answer"|"point")

With no path it takes a screenshot of the main display through the bridge, asks the
vision model, and deletes the screenshot afterwards (kept only in debug: config
`debug: true`, `safety.screenshots.persist: true`, or env TIMMY_DEBUG=1).

The models come from ``ctx.extras["models"] = (manager, backend)``; the agent puts
them there. In point mode the answer includes a point in global screen points, ready
for input_click, when the screenshot's scale/origin are known (always for our own
screenshots; for a given path only if it was registered with ``remember_shot``).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .base import Tier, Tool, ToolContext, ToolResult, cfg_data, params, short
from .fs import blocked_result, is_blocked, resolve_path
from .ui import bridge_call

# Screenshot geometry by path, so look(path=…) on a screenshot taken earlier (by the
# screenshot tool or the browser) can still give screen points. Bounded, newest kept.
_SHOTS: dict[str, dict[str, Any]] = {}
_SHOTS_MAX = 32

NO_MODELS = ("The vision model isn't available in this session (no model manager was given to the tools), "
             "so look can't run. Use ocr on a screenshot to read text instead.")


def _browser_page_active(ctx) -> bool:
    sess = (getattr(ctx, "extras", None) or {}).get("browser")
    page = getattr(sess, "page", None) if sess is not None else None
    try:
        return page is not None and not page.is_closed() and not str(page.url).startswith("about:")
    except Exception:
        return False


def remember_shot(path: str | os.PathLike[str], scale: float | None, origin: Any = None) -> None:
    """Record a screenshot's scale (pixels per point) and origin (screen points)."""
    if not scale:
        return
    _SHOTS[str(Path(path).expanduser().resolve())] = {"scale": float(scale), "origin": list(origin or [0, 0])[:2]}
    while len(_SHOTS) > _SHOTS_MAX:
        _SHOTS.pop(next(iter(_SHOTS)))


def _debug(ctx: ToolContext) -> bool:
    d = cfg_data(ctx.cfg)
    if d.get("debug"):
        return True
    if ((d.get("safety") or {}).get("screenshots") or {}).get("persist"):
        return True
    return os.environ.get("TIMMY_DEBUG", "").lower() in ("1", "true", "yes")


def _models(ctx: ToolContext) -> tuple[Any, Any] | None:
    extras = getattr(ctx, "extras", None) or {}
    pair = extras.get("models") if isinstance(extras, dict) else None
    if isinstance(pair, (tuple, list)) and len(pair) == 2 and all(p is not None for p in pair):
        return pair[0], pair[1]
    return None


class Look(Tool):
    name = "look"
    description = ("Look at the screen (or an image file) with the vision model. mode=answer: ask a question "
                   "about what is visible. mode=point: give a click instruction like \"Click the Wi-Fi toggle\" "
                   "and get its screen point for input_click. Prefer ui_tree when the app exposes its controls.")
    parameters = params({
        "question": {"type": "string", "description": "the question, or for mode=point what to click"},
        "path": {"type": "string", "description": "image to look at; default: a fresh screenshot of the open browser page, else of the screen"},
        "mode": {"type": "string", "enum": ["answer", "point"], "default": "answer"},
    }, ["question"])
    category = "ui"
    timeout_s = 150          # may include loading the model (and starting the router)
    output_cap = 2000
    priority = 12

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        if not args.get("path"):
            return Tier.READ
        try:
            return Tier.DANGEROUS if is_blocked(resolve_path(args["path"], ctx), ctx) else Tier.READ
        except Exception:
            return Tier.WIDE

    def plain(self, args: dict) -> str:
        where = args.get("path") or "the screen"
        if (args.get("mode") or "answer") == "point":
            return f"Find where to click on {where}: \"{short(args.get('question', ''), 60)}\"."
        return f"Look at {where} and answer: \"{short(args.get('question', ''), 60)}\"."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        from ..perception.vision import VisionError, look

        question = str(args.get("question") or "").strip()
        mode = args.get("mode") or "answer"
        if not question:
            return ToolResult(ok=False, output="look needs a question", data={"error": "bad_args"})
        models = _models(ctx)
        if models is None:
            return ToolResult(ok=False, output=NO_MODELS, data={"error": "no_models"})
        manager, backend = models

        shot_path: Path | None = None
        scale = origin = None
        if args.get("path"):
            p = resolve_path(args["path"], ctx)
            if is_blocked(p, ctx):
                return blocked_result(p)
            if not p.is_file():
                return ToolResult(ok=False, output=f"{p} does not exist", data={"error": "not_found"})
            geo = _SHOTS.get(str(p.resolve())) or {}
            scale, origin = geo.get("scale"), geo.get("origin")
            source = f"look:{p}"
        elif _browser_page_active(ctx):
            # Looking at "the page" while Timmy's own browser is open: screenshot the page, not the Mac screen
            sess = ctx.extras["browser"]
            p = shot_path = Path(str(await sess.screenshot()))
            scale, origin = None, None   # page pixels, not screen points
            source = f"look:{sess.page.url}"
        else:
            res, err = await bridge_call(ctx, "screenshot", target="screen")
            if err:
                return err
            if not res.get("path"):
                return ToolResult(ok=False, output="the bridge returned no screenshot path",
                                  data={"error": "internal"})
            p = shot_path = Path(str(res["path"])).expanduser()
            scale, origin = res.get("scale"), res.get("origin")
            source = "look:screen"

        try:
            out = await look(ctx.cfg, manager, backend, p, question, mode, scale=scale, origin=origin)
        except (VisionError, ValueError) as e:
            return ToolResult(ok=False, output=f"look failed: {e}", data={"error": "vision"})
        except Exception as e:
            code = "budget" if type(e).__name__ == "BudgetError" else "model"
            return ToolResult(ok=False, output=f"look failed ({type(e).__name__}): {e}", data={"error": code})
        finally:
            if shot_path is not None and not _debug(ctx):
                try:
                    shot_path.unlink()
                except OSError:
                    pass

        kept = str(shot_path) if (shot_path is not None and _debug(ctx)) else None
        data = {k: out.get(k) for k in ("mode", "answer", "point", "pixel", "model", "latency_s", "load_s",
                                        "image_w", "image_h")}
        data["path"] = kept if shot_path is not None else str(p)
        if mode == "point":
            if out.get("pixel") is None:
                text = (f"The vision model couldn't point at \"{short(question, 80)}\" "
                        f"(it said: {short(out.get('raw', ''), 160)}). Try ui_tree, or rephrase.")
                return ToolResult(ok=False, output=text, untrusted=True, source=source,
                                  data={**data, "error": "no_point"})
            px, py = out["pixel"]
            if out.get("point"):
                x, y = out["point"]
                text = (f"\"{short(out.get('answer') or question, 60)}\" is at screen point ({x:g}, {y:g}) "
                        f"(pixel {px:g},{py:g} of {out['image_w']}×{out['image_h']}). "
                        f"Use input_click with x={x:g}, y={y:g}; check the result afterwards, the model can be off.")
            else:
                text = (f"\"{short(out.get('answer') or question, 60)}\" is at pixel ({px:g}, {py:g}) of the "
                        f"{out['image_w']}×{out['image_h']} image. Its screen position is unknown "
                        f"(not a Timmy screenshot), so don't click it directly.")
            return ToolResult(ok=True, output=text, untrusted=True, source=source, data=data)
        answer = out.get("answer") or "(the vision model gave no answer)"
        return ToolResult(ok=True, output=answer, untrusted=True, source=source, data=data)


__all__ = ["Look", "remember_shot"]
