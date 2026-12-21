"""The router-v2 and compute benchmarks, run without models (fake classifier / fake backend)."""
from __future__ import annotations

import importlib.util
import shutil
import uuid
from pathlib import Path

import pytest
import yaml

EVAL = Path(__file__).resolve().parents[2] / "eval" / "router"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, EVAL / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prompt_set_shape():
    items = yaml.safe_load((EVAL / "prompts.yaml").read_text())
    ids = [it["id"] for it in items]
    assert len(ids) == len(set(ids)) and len(items) >= 180
    new = [it for it in items if int(it["id"][1:]) >= 141]
    assert len(new) >= 40 and sum(1 for it in items if it["category"] == "ambiguous") >= 8
    for it in items:
        assert it["route"] in ("chat", "tool") and isinstance(it["needs_vision"], bool)


def test_compute_set_shape():
    items = yaml.safe_load((EVAL / "compute_set.yaml").read_text())
    chat = sum(1 for it in items if it["kind"] == "chat")
    assert len(items) >= 40 and 0.4 <= chat / len(items) <= 0.6
    for it in items:
        assert not any(w in it["text"].lower() for w in ("http", "www.", "web", "online", "google"))


def test_score_counts_error_directions():
    b = _load("bench_router_v2")
    items = [{"id": "r001", "text": "a", "route": "chat", "category": "x", "needs_vision": False, "needs_browser": False},
             {"id": "r002", "text": "b", "route": "tool", "category": "x", "needs_vision": False, "needs_browser": True},
             {"id": "r150", "text": "c", "route": "tool", "category": "x", "needs_vision": False, "needs_browser": False},
             {"id": "r151", "text": "d", "route": "chat", "category": "ambiguous", "needs_vision": False,
              "needs_browser": False}]
    preds = {"r001": {"route": "tool"}, "r002": {"route": "tool", "needs_browser": True}, "r150": {"route": "chat"},
             "r151": {"route": "tool"}}
    s = b.score(items, preds)
    assert (s["n"], s["correct"], s["chat_to_tool"], s["tool_to_chat"]) == (3, 1, ["r001"], ["r150"])
    assert s["browser_flag_acc_on_tool"] == 1.0
    assert b.score(items, preds, "heldout")["n"] == 1
    assert not b.meets_bar(s)


async def test_router_bench_runs_with_a_fake_classifier():
    b = _load("bench_router_v2")
    items = b.load_items()
    rules = b.run_rules(items)
    variants = {"fake": await b.run_classifier(items, b.FakeClassifier(items))}
    s = b.summarize(items, rules, variants)
    assert s["best"] == "fake" and s["rules"]["all"]["coverage"] > 0.5
    md = b.render_md(s, items, {"date": "x", "min_confidence": 0.6, "model": "fake", "mode": "fake",
                                "verdict": b.verdict(s, None)})
    assert "## Combined" in md and "held-out" in md


async def test_compute_bench_fake_backend_end_to_end():
    c = _load("bench_compute")
    root = Path.home() / "timmy-sandbox" / f"test-compute-{uuid.uuid4().hex[:8]}"
    try:
        s = await c.main(["--fake-backend", "--limit", "2", "--sandbox", str(root), "--out", str(root / "out")])
        on, off = s["router-on"], s["tool-always"]
        assert on["n"] == off["n"] == 4
        assert on["routed_chat"] == 2 and off["routed_chat"] == 0          # tool-always never chats
        assert off["route_errors"]["tool_to_chat"] == [] and on["errors"] == [] and off["errors"] == []
        assert on["chat"]["total_tokens"] < off["chat"]["total_tokens"]   # the persona prompt is smaller
        assert "qwen3.5-4b-text" in off["models_loaded"]
        assert (root / "ws" / "todo.md").exists() and list((root / "out").glob("*-compute.md"))
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_compute_bench_refuses_a_sandbox_outside_timmy_sandbox(tmp_path):
    import asyncio
    c = _load("bench_compute")
    with pytest.raises(SystemExit):
        asyncio.run(c.main(["--fake-backend", "--sandbox", str(tmp_path)]))
