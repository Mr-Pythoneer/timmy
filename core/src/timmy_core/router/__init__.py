"""Timmy's router: chat or tool? (docs/phase4-contracts.md §1, DECISIONS D-20).

    route = await Router(cfg, manager, backend).route("open spotify")

1. Rules first, at zero model cost (`rules.py`). A rule hit with confidence >= 0.85
   is final.
2. Otherwise the classifier (`classifier.py`, chat-role model, few-shot, JSON schema).
3. Combination (`combine`): classifier confidence below `router.min_confidence`
   (default 0.6) -> tool. A weak "tool" rule beats a "chat" classifier answer,
   because talking when the user wanted something done is the bad error.
4. Classifier errors -> tool.

`router.enabled: false` (the default until D-20's bar is met): rules still run, for
the log and the categories, but the answer is always "tool".

Every decision goes to ~/.timmy/logs/router.jsonl (text hash + first 80 chars) and to
the audit log as kind "route".
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from ..agent.prompt import _CATEGORY_WORDS, pick_categories
from .classifier import Classifier, ClassifierResult
from .rules import RULE_CONFIDENT, RuleHit, apply_rules

ALL_CATEGORIES = frozenset({"os", "files", "ui", "web", "meta"})
DEFAULT_MIN_CONFIDENCE = 0.6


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
    extra: dict = field(default_factory=dict)   # what the rules/classifier said, for the log and the bench

    def as_dict(self) -> dict:
        d = asdict(self)
        d["categories"] = sorted(self.categories)
        return d


def categories_for(text: str, *, needs_vision: bool = False, needs_browser: bool = False,
                   allowed: set[str] | frozenset[str] = ALL_CATEGORIES) -> set[str]:
    """Tool categories for a request: the loop's word match, plus what the flags say.

    The agent narrows again with `pick_categories(text, categories)`. A flag category the
    words didn't match would be dropped by that second pass, so in that case only the
    flag categories are passed: the loop's fallback then offers exactly those.
    """
    import re
    t = text.lower()
    matched = {c for c, rx in _CATEGORY_WORDS.items() if c in allowed and re.search(rx, t)}
    flags = ({"web"} if needs_browser else set()) | ({"ui"} if needs_vision else set())
    flags &= set(allowed)
    meta = {"meta"} & set(allowed)
    if flags - matched:
        return flags | meta
    if not matched:
        return set(allowed)          # nothing to go on: let the loop decide from everything
    return pick_categories(text, set(allowed)) | flags | meta


def combine(hit: RuleHit | None, cls: ClassifierResult | None, *, min_confidence: float = DEFAULT_MIN_CONFIDENCE,
            classifier_error: str | None = None) -> tuple[str, bool, bool, float, str, str]:
    """The routing decision from a rule hit and a classifier answer (either may be None).

    Returns (route, needs_vision, needs_browser, confidence, source, reason). Pure, so the
    benchmark can replay cached classifier answers through exactly the router's logic.
    """
    if hit is not None and hit.confidence >= RULE_CONFIDENT:
        return hit.route, hit.needs_vision, hit.needs_browser, hit.confidence, "rules", hit.reason
    if cls is None:
        why = f"classifier unavailable ({classifier_error})" if classifier_error else "no confident rule, no classifier"
        vis = bool(hit and hit.needs_vision)
        brw = bool(hit and hit.needs_browser)
        return "tool", vis, brw, (hit.confidence if hit else 0.0), "default", why + " -> tool"
    vis = cls.needs_vision or bool(hit and hit.needs_vision)
    brw = cls.needs_browser or bool(hit and hit.needs_browser)
    if cls.confidence < min_confidence:
        return "tool", vis, brw, cls.confidence, "classifier", \
            f"classifier said {cls.route} at {cls.confidence:.2f} < {min_confidence} -> tool"
    if hit is not None and hit.route == "tool" and cls.route == "chat":
        return "tool", vis, brw, hit.confidence, "rules", f"weak tool rule ({hit.reason}) beats chat classifier"
    if cls.route == "chat":
        return "chat", False, False, cls.confidence, "classifier", "classifier"
    return "tool", vis, brw, cls.confidence, "classifier", "classifier"


class Router:
    def __init__(self, cfg: Any, manager: Any, backend: Any, *, classifier: Classifier | None = None,
                 audit: Any = None, log_path: Path | str | None = None, session: str | None = None):
        self.cfg, self.manager, self.backend = cfg, manager, backend
        rc = (getattr(cfg, "data", {}) or {}).get("router", {}) or {}
        self.enabled = bool(rc.get("enabled", False))
        self.rules_first = bool(rc.get("rules_first", True))
        self.min_confidence = float(rc.get("min_confidence", DEFAULT_MIN_CONFIDENCE))
        self.classifier = classifier if classifier is not None else (
            Classifier(cfg, manager, backend) if rc.get("classifier_role", "chat") else None)
        self.audit = audit
        self.session = session
        if log_path is None:
            home = getattr(cfg, "home", None)
            log_path = (Path(home) / "logs" / "router.jsonl") if home is not None else None
        self.log_path = Path(log_path).expanduser() if log_path else None

    async def route(self, text: str, *, has_image: bool = False) -> Route:
        t0 = time.monotonic()
        hit = apply_rules(text, has_image=has_image) if self.rules_first or not self.enabled else None
        extra: dict[str, Any] = {"rule": asdict(hit) if hit else None}
        if not self.enabled:
            vis, brw = bool(hit and hit.needs_vision), bool(hit and hit.needs_browser)
            would = f"rules: {hit.route} ({hit.reason})" if hit else "rules: no match"
            r = Route("tool", categories_for(text, needs_vision=vis, needs_browser=brw), vis, brw,
                      hit.confidence if hit else 0.0, "default", f"router disabled (D-20); {would}",
                      0.0, extra)
        else:
            cls, err = None, None
            if not (hit and hit.confidence >= RULE_CONFIDENT) and self.classifier is not None:
                try:
                    cls = await self.classifier.classify(text)
                    extra["classifier"] = {"route": cls.route, "confidence": cls.confidence,
                                           "self_confidence": cls.self_confidence,
                                           "needs_vision": cls.needs_vision, "needs_browser": cls.needs_browser,
                                           "ms": round(cls.ms, 1)}
                except Exception as e:   # model missing, budget, bad JSON: the safe answer is the tool model
                    err = repr(e)[:200]
                    extra["classifier_error"] = err
            route, vis, brw, conf, source, reason = combine(hit, cls, min_confidence=self.min_confidence,
                                                            classifier_error=err)
            if has_image:
                route, vis = "tool", True
            cats = categories_for(text, needs_vision=vis, needs_browser=brw) if route == "tool" else set()
            r = Route(route, cats, vis, brw, round(float(conf), 4), source, reason, 0.0, extra)  # type: ignore[arg-type]
        r.ms = round((time.monotonic() - t0) * 1000, 2)
        self._log(text, r)
        return r

    def _log(self, text: str, r: Route) -> None:
        rec = {"t": time.time(), "sha256": hashlib.sha256(text.encode()).hexdigest()[:16], "text": text[:80],
               "route": r.route, "source": r.source, "reason": r.reason, "confidence": r.confidence,
               "categories": sorted(r.categories), "needs_vision": r.needs_vision,
               "needs_browser": r.needs_browser, "ms": r.ms, "enabled": self.enabled}
        if self.log_path is not None:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError:
                pass   # the router log is a convenience; the audit record below is the real one
        if self.audit is not None:
            kw = {"session": self.session} if self.session else {}
            self.audit.write(kind="route", summary=f"{r.route} via {r.source}: {r.reason}"[:300],
                             route=r.route, source=r.source, confidence=r.confidence, ms=r.ms,
                             text_sha256=rec["sha256"], **kw)


__all__ = ["ALL_CATEGORIES", "Classifier", "ClassifierResult", "Route", "Router", "RuleHit", "apply_rules",
           "categories_for", "combine", "pick_categories"]
