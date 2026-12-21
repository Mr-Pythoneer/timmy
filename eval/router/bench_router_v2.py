"""Phase 4 router benchmark: rules only, classifier only, and the two combined.

Runs every labelled prompt in prompts.yaml through
  - the rules (`timmy_core.router.rules`, zero model cost),
  - the classifier (chat-role model, JSON schema, temperature 0) for each prompt variant,
  - the router's own combination logic (`timmy_core.router.combine`) on those answers,
and reports accuracy, error directions (chat->tool wastes compute; tool->chat is the bad
one), the 'tricky' subset, flag accuracy, and latency. Ambiguous prompts are excluded
from accuracy. Prompts r141+ were written before the Phase 4 rules were tuned and are
reported as a held-out split.

With --handoff, every prompt the best combined router sends to chat is also answered by
the chat path (`timmy_core.chat.chat_reply`), to measure how many tool->chat errors
the [[DO]] hand-off catches and how many chat prompts it wrongly hands off.

Usage (from timmy/core):
    uv run python ../eval/router/bench_router_v2.py [--variants v1-zero-shot,v2-fewshot12] [--handoff]
    uv run python ../eval/router/bench_router_v2.py --fake      # no model: a scripted classifier
Writes docs/measurements/<date>-router-v2.{json,md} (with --fake: under ~/timmy-sandbox/router/).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import statistics
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))
from timmy_core.router import combine  # noqa: E402
from timmy_core.router.classifier import PROMPTS, ClassifierResult  # noqa: E402
from timmy_core.router.rules import RULE_CONFIDENT, RuleHit, apply_rules  # noqa: E402

HERE = Path(__file__).parent
REPO = HERE.parents[1]
HELDOUT_FROM = 141
SWEEP = [0.5, 0.6, 0.7, 0.8, 0.9]


def load_items(path: Path = HERE / "prompts.yaml") -> list[dict]:
    return yaml.safe_load(path.read_text())


def split_of(item: dict) -> str:
    return "heldout" if int(item["id"][1:]) >= HELDOUT_FROM else "phase1"


def is_tricky(item: dict) -> bool:
    return str(item.get("note", "")).startswith("TRICKY")


def has_image(item: dict) -> bool:
    return "[image attached" in item["text"].lower()


# ---------- running ----------

def run_rules(items: list[dict]) -> dict[str, dict]:
    out = {}
    for it in items:
        t0 = time.perf_counter()
        hit = apply_rules(it["text"], has_image=has_image(it))
        us = (time.perf_counter() - t0) * 1e6
        out[it["id"]] = {"hit": asdict(hit) if hit else None, "us": round(us, 1)}
    return out


async def run_classifier(items: list[dict], clf: Any) -> dict[str, dict]:
    out = {}
    await _safe(clf.classify("hi"))   # warm-up (prompt cache, first-token latency)
    for it in items:
        try:
            r: ClassifierResult = await clf.classify(it["text"])
            out[it["id"]] = {"route": r.route, "needs_vision": r.needs_vision, "needs_browser": r.needs_browser,
                             "confidence": r.confidence, "self_confidence": r.self_confidence, "ms": round(r.ms, 1),
                             "prompt_tokens": (r.usage or {}).get("prompt_tokens")}
        except Exception as e:
            out[it["id"]] = {"error": repr(e)[:200]}
    return out


async def _safe(coro):
    try:
        return await coro
    except Exception:
        return None


# ---------- scoring ----------

def _hit(d: dict | None) -> RuleHit | None:
    return RuleHit(**d) if d else None


def _cls(d: dict | None) -> ClassifierResult | None:
    if not d or "error" in d:
        return None
    return ClassifierResult(d["route"], d["needs_vision"], d["needs_browser"], d["confidence"],
                            d.get("self_confidence", d["confidence"]), d.get("ms", 0.0))


def combined_rows(items: list[dict], rules: dict, cls: dict, min_confidence: float) -> dict[str, dict]:
    out = {}
    for it in items:
        hit = _hit(rules[it["id"]]["hit"])
        c = _cls(cls.get(it["id"]))
        err = (cls.get(it["id"]) or {}).get("error")
        route, vis, brw, conf, source, reason = combine(hit, c, min_confidence=min_confidence, classifier_error=err)
        if has_image(it):
            route, vis = "tool", True
        used_cls = source != "rules" or not (hit and hit.confidence >= RULE_CONFIDENT)
        ms = rules[it["id"]]["us"] / 1000 + ((cls.get(it["id"]) or {}).get("ms", 0.0) if used_cls else 0.0)
        out[it["id"]] = {"route": route, "needs_vision": vis, "needs_browser": brw, "confidence": conf,
                         "source": source, "reason": reason, "ms": round(ms, 2)}
    return out


def score(items: list[dict], preds: dict[str, dict | None], split: str = "all") -> dict:
    """preds[id] = {"route", "needs_vision"?, "needs_browser"?} or None (no answer / not covered)."""
    rows = [it for it in items if it["category"] != "ambiguous" and (split == "all" or split_of(it) == split)]
    n = len(rows)
    answered = [it for it in rows if preds.get(it["id"])]
    ok = [it for it in answered if preds[it["id"]]["route"] == it["route"]]
    c2t = [it["id"] for it in answered if it["route"] == "chat" and preds[it["id"]]["route"] == "tool"]
    t2c = [it["id"] for it in answered if it["route"] == "tool" and preds[it["id"]]["route"] == "chat"]
    tricky = [it for it in rows if is_tricky(it)]
    tool_ok = [it for it in ok if it["route"] == "tool"]
    vis = sum(1 for it in tool_ok if bool(preds[it["id"]].get("needs_vision")) == it["needs_vision"])
    brw = sum(1 for it in tool_ok if bool(preds[it["id"]].get("needs_browser")) == it["needs_browser"])
    return {"n": n, "answered": len(answered), "correct": len(ok),
            "accuracy": round(len(ok) / max(1, len(answered)), 4),
            "accuracy_all": round(len(ok) / max(1, n), 4),     # unanswered counted wrong
            "coverage": round(len(answered) / max(1, n), 4),
            "tricky_n": len(tricky), "tricky_correct": sum(1 for it in tricky if it in ok),
            "chat_to_tool": c2t, "tool_to_chat": t2c,
            "vision_flag_acc_on_tool": round(vis / max(1, len(tool_ok)), 4),
            "browser_flag_acc_on_tool": round(brw / max(1, len(tool_ok)), 4)}


def meets_bar(s: dict) -> bool:
    """D-20: >= 90% accuracy with <= 3 tool->chat errors (on the full labelled set)."""
    return s["accuracy_all"] >= 0.90 and len(s["tool_to_chat"]) <= 3


def summarize(items: list[dict], rules: dict, variants: dict[str, dict], min_confidence: float = 0.6) -> dict:
    confident = {i: (r["hit"] if r["hit"] and r["hit"]["confidence"] >= RULE_CONFIDENT else None)
                 for i, r in rules.items()}
    out: dict[str, Any] = {"rules": {s: score(items, confident, s) for s in ("all", "phase1", "heldout")}}
    out["rules"]["latency_us_median"] = statistics.median(r["us"] for r in rules.values())
    out["classifier"], out["combined"], out["sweep"] = {}, {}, {}
    for name, cls in variants.items():
        preds = {i: (c if "error" not in c else None) for i, c in cls.items()}
        ms = [c["ms"] for c in cls.values() if "ms" in c]
        out["classifier"][name] = {s: score(items, preds, s) for s in ("all", "phase1", "heldout")}
        out["classifier"][name]["errors"] = sum(1 for c in cls.values() if "error" in c)
        out["classifier"][name]["median_ms"] = round(statistics.median(ms), 1) if ms else None
        pt = [c.get("prompt_tokens") for c in cls.values() if c.get("prompt_tokens")]
        out["classifier"][name]["median_prompt_tokens"] = statistics.median(pt) if pt else None
        comb = combined_rows(items, rules, cls, min_confidence)
        out["combined"][name] = {s: score(items, comb, s) for s in ("all", "phase1", "heldout")}
        cms = [r["ms"] for r in comb.values()]
        out["combined"][name]["mean_ms"] = round(statistics.mean(cms), 1)
        out["combined"][name]["median_ms"] = round(statistics.median(cms), 2)
        out["combined"][name]["classifier_calls"] = sum(1 for r in comb.values() if r["source"] != "rules")
        out["combined"][name]["meets_d20"] = meets_bar(out["combined"][name]["all"])
        out["combined"][name]["rows"] = comb
        out["sweep"][name] = {}
        for mc in SWEEP:
            s = score(items, combined_rows(items, rules, cls, mc), "all")
            out["sweep"][name][str(mc)] = {"accuracy": s["accuracy_all"], "c2t": len(s["chat_to_tool"]),
                                           "t2c": len(s["tool_to_chat"])}
    if variants:
        best = max(variants, key=lambda v: (out["combined"][v]["meets_d20"], out["combined"][v]["all"]["accuracy_all"],
                                            -len(out["combined"][v]["all"]["tool_to_chat"]),
                                            out["classifier"][v]["all"]["accuracy_all"]))   # ties: the better classifier
        out["best"] = best
    return out


# ---------- report ----------

def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def render_md(summary: dict, items: list[dict], meta: dict) -> str:
    text = {it["id"]: it["text"] for it in items}
    r = summary["rules"]
    n_amb = sum(1 for it in items if it["category"] == "ambiguous")
    L = [f"# Router v2 — {meta['date']}", "",
         f"{len(items)} labelled prompts (`eval/router/prompts.yaml`), {n_amb} `ambiguous` excluded from accuracy, "
         f"so n = {r['all']['n']} ({r['phase1']['n']} from Phase 1, {r['heldout']['n']} new). "
         f"The new ones (r{HELDOUT_FROM}+) were written before the rules were tuned: the **held-out** column is "
         "the honest estimate for unseen phrasing. The Phase 1 prompts were in view while the rules were written, "
         "so rules accuracy there is optimistic.", "",
         f"Classifier model: `{meta.get('model')}` ({meta.get('mode')}), JSON-schema constrained, temperature 0, "
         "thinking off. Confidence = probability of the chosen route token from llama-server logprobs "
         "(top-10 alternatives, chat vs tool), falling back to the model's own number.", "",
         "## Rules only (zero model cost)", "",
         "| split | coverage (conf ≥ 0.85) | accuracy on covered | chat→tool | tool→chat | tricky correct |",
         "|---|---|---|---|---|---|"]
    for s in ("all", "phase1", "heldout"):
        x = r[s]
        L.append(f"| {s} | {x['answered']}/{x['n']} ({_pct(x['coverage'])}) | {_pct(x['accuracy'])} | "
                 f"{len(x['chat_to_tool'])} | {len(x['tool_to_chat'])} | {x['tricky_correct']}/{x['tricky_n']} |")
    L += ["", f"Median rules latency: {r['latency_us_median']:.0f} µs.", ""]
    errs = r["all"]["chat_to_tool"] + r["all"]["tool_to_chat"]
    if errs:
        L += ["Rule errors: " + "; ".join(f"`{i}` {text[i]!r}" for i in errs), ""]

    L += ["## Classifier only (every prompt)", "",
          "| prompt variant | accuracy (all) | phase1 | held-out | tricky | chat→tool | tool→chat | vision flag* | "
          "browser flag* | errors | median latency | prompt tokens |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for v, c in summary["classifier"].items():
        a = c["all"]
        L.append(f"| {v} | **{_pct(a['accuracy_all'])}** | {_pct(c['phase1']['accuracy_all'])} | "
                 f"{_pct(c['heldout']['accuracy_all'])} | {a['tricky_correct']}/{a['tricky_n']} | "
                 f"{len(a['chat_to_tool'])} | {len(a['tool_to_chat'])} | {_pct(a['vision_flag_acc_on_tool'])} | "
                 f"{_pct(a['browser_flag_acc_on_tool'])} | {c['errors']} | {c['median_ms']} ms | "
                 f"{c['median_prompt_tokens']} |")
    L += ["", "\\* flag accuracy over the tool prompts the classifier routed correctly.", "",
          f"## Combined (rules first, classifier for the rest, `min_confidence` {meta['min_confidence']})", "",
          "| prompt variant | accuracy (all) | phase1 | held-out | chat→tool | tool→chat | classifier calls | "
          "mean latency | D-20 bar (≥ 90%, ≤ 3 tool→chat) |", "|---|---|---|---|---|---|---|---|---|"]
    for v, c in summary["combined"].items():
        a = c["all"]
        L.append(f"| {v} | **{_pct(a['accuracy_all'])}** | {_pct(c['phase1']['accuracy_all'])} | "
                 f"{_pct(c['heldout']['accuracy_all'])} | {len(a['chat_to_tool'])} | {len(a['tool_to_chat'])} | "
                 f"{c['classifier_calls']}/{len(items)} | {c['mean_ms']} ms | {'**met**' if c['meets_d20'] else 'not met'} |")
    best = summary.get("best")
    if best:
        b = summary["combined"][best]
        L += ["", f"### Errors of the best combination (`{best}`)", ""]
        for kind in ("tool_to_chat", "chat_to_tool"):
            for i in b["all"][kind]:
                row = b["rows"][i]
                L.append(f"- {kind.replace('_to_', '→')} `{i}` {text[i]!r} — {row['source']}: {row['reason']}")
        L += ["", "### min_confidence sweep (combined, all)", "",
              "| min_confidence | " + " | ".join(summary["sweep"]) + " |",
              "|---|" + "---|" * len(summary["sweep"])]
        for mc in SWEEP:
            L.append(f"| {mc} | " + " | ".join(
                f"{_pct(s[str(mc)]['accuracy'])} ({s[str(mc)]['c2t']}/{s[str(mc)]['t2c']})"
                for s in summary["sweep"].values()) + " |")
        L += ["", "Cells: accuracy (chat→tool / tool→chat)."]
    if summary.get("handoff"):
        h = summary["handoff"]
        L += ["", "## Chat hand-off safety net (`[[DO]]`)", "",
              f"Every non-ambiguous prompt the `{meta.get('handoff_rows_from') or summary.get('best')}` router "
              f"sent to chat was answered by the chat path "
              f"(`{meta.get('model')}`, persona prompt). As in `TimmySession`, only chat routes that did not come "
              f"from a confident rule get the [[DO]] instruction ({h['allowed_n']} of {h['chat_n'] + h['t2c_n']}); "
              "a reply that claims an action hands off either way.", "",
              f"- tool prompts wrongly routed to chat: {h['t2c_n']}; caught by the hand-off: {h['t2c_caught']} "
              f"→ **effective tool→chat errors: {h['t2c_n'] - h['t2c_caught']}**",
              f"- chat prompts answered by the chat path: {h['chat_n']}; wrongly handed off: {h['chat_handoff']} "
              f"({', '.join(h['chat_handoff_ids']) or 'none'})",
              f"- median chat reply time: {h['median_ms']} ms", ""]
        for s in h.get("samples", [])[:8]:
            L.append(f"  - *{s['text']}* → {s['reply'] or '[[DO]]'}")
    L += ["", "## Verdict", "", meta.get("verdict", ""), ""]
    return "\n".join(L) + "\n"


# ---------- fake classifier (no model) ----------

class FakeClassifier:
    """Answers from the labels with deterministic mistakes, so the bench runs without a model."""

    def __init__(self, items: list[dict], wrong_every: int = 7):
        self.gold = {it["text"]: it for it in items}
        self.k = wrong_every
        self.i = 0

    async def classify(self, text: str) -> ClassifierResult:
        self.i += 1
        it = self.gold.get(text, {"route": "chat", "needs_vision": False, "needs_browser": False})
        route = it["route"]
        if self.i % self.k == 0:
            route = "chat" if route == "tool" else "tool"
        return ClassifierResult(route, it["needs_vision"], it["needs_browser"], 0.55 if self.i % 11 == 0 else 0.95,
                                0.9, 1.0)


async def handoff_check(items: list[dict], rows: dict, cfg: Any, mgr: Any, be: Any) -> dict:
    from timmy_core.chat import chat_reply
    chat_items = [it for it in items if it["category"] != "ambiguous" and rows[it["id"]]["route"] == "chat"]
    t2c = [it for it in chat_items if it["route"] == "tool"]
    res, ms = {}, []
    for it in chat_items:   # same policy as TimmySession: only non-rule chat routes may hand off
        allow = rows[it["id"]]["source"] != "rules"
        r = await chat_reply(cfg, mgr, be, it["text"], [], allow_handoff=allow)
        res[it["id"]] = {"handoff": r.handoff, "reply": r.text, "reason": r.reason, "ms": round(r.ms),
                         "allow_handoff": allow}
        ms.append(r.ms)
    chat_ok = [it for it in chat_items if it["route"] == "chat"]
    wrong = [it["id"] for it in chat_ok if res[it["id"]]["handoff"]]
    return {"t2c_n": len(t2c), "t2c_caught": sum(1 for it in t2c if res[it["id"]]["handoff"]),
            "t2c_ids": [it["id"] for it in t2c], "chat_n": len(chat_ok), "chat_handoff": len(wrong),
            "chat_handoff_ids": wrong, "median_ms": round(statistics.median(ms)) if ms else None,
            "allowed_n": sum(1 for r in res.values() if r["allow_handoff"]),
            "rows": res, "samples": [{"text": it["text"], "reply": res[it["id"]]["reply"]} for it in chat_items[::9]]}


def verdict(summary: dict, handoff: dict | None) -> str:
    best = summary.get("best")
    if not best:
        return "Rules only; no classifier was run."
    b = summary["combined"][best]["all"]
    lines = [f"Best: `{best}` combined, {_pct(b['accuracy_all'])} on n={b['n']}, "
             f"{len(b['tool_to_chat'])} tool→chat and {len(b['chat_to_tool'])} chat→tool errors."]
    if summary["combined"][best]["meets_d20"]:
        lines.append("This meets the D-20 bar (≥ 90% with ≤ 3 tool→chat errors).")
    else:
        lines.append("This does **not** meet the D-20 bar; `router.enabled` stays false.")
    h = summary["heldout_best"] = summary["combined"][best]["heldout"]
    lines.append(f"Held-out split only: {_pct(h['accuracy_all'])} on n={h['n']} "
                 f"({len(h['tool_to_chat'])} tool→chat).")
    if handoff:
        lines.append(f"With the chat hand-off, effective tool→chat errors: "
                     f"{handoff['t2c_n'] - handoff['t2c_caught']}; chat prompts wrongly handed off: "
                     f"{handoff['chat_handoff']} of {handoff['chat_n']}.")
    return " ".join(lines)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variants", default=",".join(PROMPTS))
    ap.add_argument("--min-confidence", type=float, default=0.6)
    ap.add_argument("--handoff", action="store_true", help="also run the chat path on chat-routed prompts")
    ap.add_argument("--fake", action="store_true", help="no model: scripted classifier (for testing the bench)")
    ap.add_argument("--out", help="output directory (default docs/measurements, or ~/timmy-sandbox/router with --fake)")
    ap.add_argument("--from-json", help="re-score and re-render a saved run (no model); the rules are re-run")
    args = ap.parse_args()
    items = load_items()
    rules = run_rules(items)
    if args.from_json:
        saved = json.loads(Path(args.from_json).read_text())
        variants, meta = saved["classifier"], saved["meta"]
        summary = summarize(items, rules, variants, meta["min_confidence"])
        handoff = saved["summary"].get("handoff")
        if handoff:
            summary["handoff"] = handoff
            meta["handoff_rows_from"] = saved["summary"].get("best")
        meta["verdict"] = verdict(summary, handoff)
        out = Path(args.out).expanduser() if args.out else Path(args.from_json).parent
        (out / f"{meta['date']}-router-v2.json").write_text(json.dumps(
            {"meta": meta, "prompts": saved.get("prompts"), "rules": rules, "classifier": variants,
             "summary": summary}, indent=1, ensure_ascii=False))
        md = render_md(summary, items, meta)
        (out / f"{meta['date']}-router-v2.md").write_text(md)
        print(md)
        return
    variants: dict[str, dict] = {}
    meta: dict[str, Any] = {"date": dt.date.today().isoformat(), "min_confidence": args.min_confidence}
    handoff = None
    if args.fake:
        meta |= {"model": "fake", "mode": "FAKE classifier, numbers mean nothing"}
        for v in args.variants.split(","):
            variants[v] = await run_classifier(items, FakeClassifier(items))
    else:
        from timmy_core.config import load_config
        from timmy_core.models.llamacpp import LlamaRouterBackend
        from timmy_core.models.manager import ModelManager
        from timmy_core.router.classifier import Classifier
        cfg = load_config()
        be = LlamaRouterBackend(cfg)
        mgr = ModelManager(cfg, be)
        try:
            model = await mgr.ensure("chat")
            meta |= {"model": model, "mode": "live"}
            for v in args.variants.split(","):
                print(f"→ {v}", flush=True)
                variants[v] = await run_classifier(items, Classifier(cfg, mgr, be, prompt=v))
            if args.handoff:
                s0 = summarize(items, rules, variants, args.min_confidence)
                print(f"→ hand-off check on {s0['best']}", flush=True)
                handoff = await handoff_check(items, s0["combined"][s0["best"]]["rows"], cfg, mgr, be)
        finally:
            await mgr.shutdown()
    summary = summarize(items, rules, variants, args.min_confidence)
    if handoff:
        summary["handoff"] = handoff
    meta["verdict"] = verdict(summary, handoff)
    out = Path(args.out).expanduser() if args.out else (
        Path.home() / "timmy-sandbox" / "router" if args.fake else REPO / "docs" / "measurements")
    out.mkdir(parents=True, exist_ok=True)
    stamp = meta["date"]
    (out / f"{stamp}-router-v2.json").write_text(json.dumps(
        {"meta": meta, "prompts": {v: PROMPTS.get(v) for v in variants}, "rules": rules, "classifier": variants,
         "summary": summary}, indent=1, ensure_ascii=False))
    md = render_md(summary, items, meta)
    (out / f"{stamp}-router-v2.md").write_text(md)
    print(md)


if __name__ == "__main__":
    asyncio.run(main())
