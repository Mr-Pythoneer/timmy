"""Run the screen-grounding benchmark against real models through Timmy's own backend.

Loads one model at a time via the llama.cpp router (so RAM stays in budget), unloads it
afterwards. Temperature is forced to 0 for every model so scores are repeatable.

    cd timmy/core && uv run python ../eval/vision/run_live.py [model ...]
"""
from __future__ import annotations

import asyncio
import datetime as dt
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "core" / "src"))
import bench_vision as bv  # noqa: E402
from timmy_core.config import REPO_ROOT, load_config  # noqa: E402
from timmy_core.models.llamacpp import LlamaRouterBackend  # noqa: E402

DEFAULT = ["qwen3.5-4b", "lfm3-vl-2b", "holo2-4b", "lfm3-omni-2b"]


async def main() -> None:
    models = sys.argv[1:] or DEFAULT
    cfg = load_config()
    be = LlamaRouterBackend(cfg)
    current = {"model": None}

    async def chat_fn(model: str, messages: list[dict]):
        if current["model"] != model:
            if current["model"]:
                await be.unload(current["model"])
            await be.load(model)
            current["model"] = model
        body = {"messages": messages, **bv.request_params(model, thinking=False), "temperature": 0.0, "seed": 42}
        t0 = time.monotonic()
        r = await be.chat(model, body)
        return (r["choices"][0]["message"].get("content") or ""), time.monotonic() - t0

    stamp = dt.date.today().isoformat()
    out = REPO_ROOT / "docs" / "measurements" / f"{stamp}-vision.json"
    try:
        await bv.run(chat_fn, models, out, md_path=out.with_suffix(".md"), verbose=True)
    finally:
        await be.stop()
    print(out.with_suffix(".md").read_text())


if __name__ == "__main__":
    asyncio.run(main())
