"""The router's classifier: the chat-role model (lfm3-1.7b) with a small few-shot prompt.

JSON-schema constrained output {"route","needs_vision","needs_browser","confidence"},
temperature 0, thinking off (docs/phase4-contracts.md §1).

Confidence: neither signal is well calibrated on a 1.7B model, so we take the lower of
(a) the probability of the chosen route token versus the other one, from llama-server's
top-10 logprobs (these are the unconstrained distribution, before the JSON grammar), and
(b) the number the model wrote. Measured 2026-12-21: the minimum cut tool->chat errors
more than either alone at the same accuracy (docs/measurements/2026-12-21-router-v2.md).

The few-shot examples are paraphrases, never copies of eval/router/prompts.yaml
items, so the benchmark doesn't grade the model on its own prompt.
"""
from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any

SCHEMA = {"type": "object", "properties": {
    "route": {"type": "string", "enum": ["chat", "tool"]},
    "needs_vision": {"type": "boolean"}, "needs_browser": {"type": "boolean"},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["route", "needs_vision", "needs_browser", "confidence"], "additionalProperties": False}

# Phase 1's zero-shot prompt (71-72%), kept as the baseline variant.
PROMPT_V1 = """You are the request router for Timmy, a Mac assistant. Decide who handles the user's message.
route "chat": greetings, small talk, jokes, opinions, advice, explanations and how-to questions answerable from general knowledge, math.
route "tool": the user wants something DONE on the Mac or web (open, click, find, create, move, send, remind, play...), or needs LIVE or LOCAL information (files, screen, battery, current news, weather, prices, latest versions).
Rule of thumb: asking HOW to do something = chat; asking Timmy to DO it, or needing live/local info = tool.
needs_vision: answering requires looking at the screen or an attached image.
needs_browser: answering requires web search or browsing.
Reply with JSON only."""

_RULES = """You route messages for Timmy, an assistant that can operate this Mac and the web.
"tool": the user wants something DONE (open, send, find, move, change a setting, play, remind...), or the answer needs LIVE or LOCAL info: this Mac's files, apps, settings, screen, calendar, mail, or anything that changes (news, weather, prices, scores, "latest").
"chat": anything answerable from general knowledge: greetings, small talk, questions about Timmy, jokes, opinions, advice, explanations, maths, and HOW-to questions.
"can you <action>?" is a request: tool. "this"/"here" with nothing pasted means the screen: tool + needs_vision.
needs_vision: must look at the screen or an image. needs_browser: needs the web."""

# (text, route, vision, browser). Paraphrases of the hard cases, not eval items.
EXAMPLES_V2: list[tuple[str, str, bool, bool]] = [
    ("hey there timmy", "chat", False, False),
    ("how do I delete a file on mac", "chat", False, False),
    ("could you open Safari?", "tool", False, False),
    ("what's 2+2", "chat", False, False),
    ("how much space is left on my disk", "tool", False, False),
    ("can you explain what recursion is", "chat", False, False),
    ("what is this warning about", "tool", True, False),
    ("what's the newest version of node", "tool", False, True),
    ("what can you do?", "chat", False, False),
    ("let Sam know I'm outside", "tool", False, False),
    ("write me a limerick about cats", "chat", False, False),
    ("which macos am I running", "tool", False, False),
]

# v3: same rules, examples rebalanced toward the classifier's Phase 1 failure mode
# (it said "chat" for questions that need local/live data).
EXAMPLES_V3: list[tuple[str, str, bool, bool]] = [
    ("hey there timmy", "chat", False, False),
    ("how do I delete a file on mac", "chat", False, False),
    ("could you open Safari?", "tool", False, False),
    ("what's 2+2", "chat", False, False),
    ("how much space is left on my disk", "tool", False, False),
    ("can you explain what recursion is", "chat", False, False),
    ("what is this warning about", "tool", True, False),
    ("what's the newest version of node", "tool", False, True),
    ("what can you do?", "chat", False, False),
    ("let Sam know I'm outside", "tool", False, False),
    ("do I have meetings today", "tool", False, False),
    ("is netflix down", "tool", False, True),
    ("python or go for a CLI tool?", "chat", False, False),
    ("my mac is really loud right now, why", "tool", False, False),
]


def _fmt(ex: tuple[str, str, bool, bool]) -> str:
    text, route, vis, brw = ex
    flags = "".join([", vision" if vis else "", ", browser" if brw else ""])
    return f"{text} -> {route}{flags}"


def build_prompt(examples: list[tuple[str, str, bool, bool]], rules: str = _RULES) -> str:
    return rules + "\nExamples:\n" + "\n".join(_fmt(e) for e in examples) + "\nReply with JSON only."


# v4/v5: the decision as a checklist ("tool if ANY of these"), aimed at v2's failure mode:
# messaging verbs, "this" on screen, and time-dependent answers routed to chat.
_CHECKLIST = """You decide who answers a message sent to Timmy, a Mac assistant.
Answer "tool" if ANY of these is true:
1. It asks Timmy to do something: open, close, play, skip, send, text, email, reply, tell someone, remind, set, change, move, find, search, add, delete, read a file, look something up. "can you ...?" asking for an action counts.
2. The answer depends on this Mac or its user: files, apps, settings, battery, disk, calendar, mail, messages, or the screen ("this"/"here" with nothing pasted).
3. The answer changes over time: weather, news, scores, prices, opening hours, "latest", "right now", "today".
Otherwise answer "chat": greetings, feelings, jokes, opinions, advice, explanations, maths, translations, and questions about HOW to do something.
needs_vision: needs the screen or an image. needs_browser: needs the web."""

EXAMPLES_V4: list[tuple[str, str, bool, bool]] = [
    ("hey there timmy", "chat", False, False),
    ("how do I delete a file on mac", "chat", False, False),
    ("could you open Safari?", "tool", False, False),
    ("ping Sam that I'm outside", "tool", False, False),
    ("what's 2+2", "chat", False, False),
    ("how much space is left on my disk", "tool", False, False),
    ("can you explain what recursion is", "chat", False, False),
    ("what is this warning about", "tool", True, False),
    ("did the lakers win yesterday", "tool", False, True),
    ("what can you do?", "chat", False, False),
    ("any new messages from mom", "tool", False, False),
    ("python or go for a CLI tool?", "chat", False, False),
]
EXAMPLES_V5 = [EXAMPLES_V4[i] for i in (1, 2, 3, 7, 8, 9)]   # 6 turns keep it under ~600 tokens

PROMPTS: dict[str, str] = {
    "v1-zero-shot": PROMPT_V1,
    "v2-fewshot12": build_prompt(EXAMPLES_V2),
    "v3-fewshot14": build_prompt(EXAMPLES_V3),
    "v4-checklist12": build_prompt(EXAMPLES_V4, _CHECKLIST),
    "v5-checklist-turns6": _CHECKLIST + "\nReply with JSON only.",
}
# Variants whose examples go in as user/assistant turns instead of the system prompt.
SHOTS: dict[str, list[tuple[str, str, bool, bool]]] = {"v5-checklist-turns6": EXAMPLES_V5}


def shot_messages(examples: list[tuple[str, str, bool, bool]]) -> list[dict]:
    out = []
    for text, route, vis, brw in examples:
        out.append({"role": "user", "content": text})
        out.append({"role": "assistant", "content": json.dumps(
            {"route": route, "needs_vision": vis, "needs_browser": brw, "confidence": 0.9})})
    return out
DEFAULT_PROMPT = "v5-checklist-turns6"


@dataclass
class ClassifierResult:
    route: str
    needs_vision: bool
    needs_browser: bool
    confidence: float           # calibrated: route-token probability when logprobs exist
    self_confidence: float      # what the model wrote
    ms: float
    raw: str = ""
    usage: dict | None = None


def _route_prob(choice: dict, route: str) -> float | None:
    """Probability of the chosen route from llama-server logprobs (None if absent).

    Finds the token that starts the value of "route" and compares the top
    alternatives that spell the start of "chat" against those that spell "tool".
    """
    content = ((choice.get("logprobs") or {}).get("content")) or []
    acc = ""
    for tok in content:
        if re.search(r'"route"\s*:\s*"$', acc):
            probs = {"chat": 0.0, "tool": 0.0}
            for alt in tok.get("top_logprobs") or [tok]:
                piece = (alt.get("token") or "").strip().strip('"').lower()
                lp = alt.get("logprob")
                if not piece or lp is None:
                    continue
                for r in probs:
                    if r.startswith(piece) or piece.startswith(r):
                        probs[r] += math.exp(lp)
            tot = probs["chat"] + probs["tool"]
            return probs[route] / tot if tot > 0 else None
        acc += tok.get("token") or ""
    return None


class Classifier:
    def __init__(self, cfg: Any, manager: Any, backend: Any, *, prompt: str | None = None,
                 role: str | None = None, logprobs: bool = True):
        rc = (getattr(cfg, "data", {}) or {}).get("router", {}) or {}
        self.cfg, self.manager, self.backend = cfg, manager, backend
        self.role = role or rc.get("classifier_role", "chat")
        name = prompt or rc.get("classifier_prompt") or DEFAULT_PROMPT
        self.prompt_name = name if name in PROMPTS else "custom"
        self.system = PROMPTS.get(name, name)
        self.logprobs = logprobs

    def body(self, model: str, text: str) -> dict:
        body: dict[str, Any] = {
            "messages": [{"role": "system", "content": self.system}, *shot_messages(SHOTS.get(self.prompt_name, [])),
                         {"role": "user", "content": text}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "route", "strict": True,
                                                                       "schema": SCHEMA}},
            "max_tokens": 60, "temperature": 0.0}
        if self.logprobs:
            body |= {"logprobs": True, "top_logprobs": 10}
        try:
            think = self.cfg.model(model).get("thinking", {})
        except Exception:
            think = {}
        if think.get("supported"):
            body["chat_template_kwargs"] = {think["kwarg"]: False}
        return body

    async def classify(self, text: str) -> ClassifierResult:
        """Raises on backend errors and on output that isn't the schema; the router turns that into "tool"."""
        model = await self.manager.ensure(self.role)
        t0 = time.monotonic()
        async with self.manager.use(model):
            r = await self.backend.chat(model, self.body(model, text))
        ms = (time.monotonic() - t0) * 1000
        choice = (r.get("choices") or [{}])[0]
        raw = (choice.get("message") or {}).get("content") or ""
        d = json.loads(raw)
        route = d["route"]
        if route not in ("chat", "tool"):
            raise ValueError(f"bad route {route!r}")
        selfc = float(d.get("confidence", 0.5))
        p = _route_prob(choice, route)
        return ClassifierResult(route=route, needs_vision=bool(d.get("needs_vision")),
                                needs_browser=bool(d.get("needs_browser")),
                                confidence=round(min(p, selfc) if p is not None else max(0.0, min(1.0, selfc)), 4),
                                self_confidence=selfc, ms=ms, raw=raw, usage=r.get("usage"))
