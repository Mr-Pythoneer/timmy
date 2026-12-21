"""The chat path: Timmy's persona on the small chat model, no tools (docs/phase4-contracts.md §2).

    res = await chat_reply(cfg, manager, backend, "tell me a joke", history)

Hand-off: the system prompt tells the model to answer exactly `[[DO]]` when the user
actually wants something done (or needs live/local data). The session then re-routes
the request to the tool path, which catches router mistakes for the price of a tiny
generation. A reply that *claims* to have done something ("I've opened Spotify") is
treated the same way: the chat model can't do anything, so the user must have wanted
an action.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

HANDOFF = "[[DO]]"
MAX_WORDS = 120

_STYLE = {
    "funny": "You're funny: quick, playful, a bit cheeky, never mean. Helpful first, funny second.",
    "plain": "You're friendly and plain-spoken. No jokes unless asked.",
}

SYSTEM = """You are {name}, a small assistant in the user's Mac menu bar. {style}
Keep replies short: 1-3 sentences, never more than about 100 words, unless the user asks for more.
Right now you have no tools: you can't see the screen, open apps, read files, send messages or look anything up. Never say you did any of that.
{handoff}Never joke about safety, money or the user's private data."""
HANDOFF_RULE = ("If the user actually wants something DONE on their Mac or the web, or needs live or personal info "
                "(their files, screen, calendar, mail, weather, news, prices), reply with exactly [[DO]] and nothing else.\n")

_CLAIM = re.compile(
    r"\b(i'?ve|i have|i just|i went ahead and|all done[,!.]? i)\s+(already\s+)?(opened|sent|created|made|moved|"
    r"deleted|renamed|set|turned|played|launched|closed|quit|saved|downloaded|emailed|texted|messaged|added|"
    r"scheduled|searched|checked|looked up|found|muted|paused|locked|reminded|copied|installed)\b|"
    r"^(opening|sending|launching|setting|turning|playing|searching|checking|looking up|muting|pausing|"
    r"locking|creating|moving|deleting|adding|emailing|texting)\b[^.!?]*\b(now|for you|right away|up)\b|"
    r"\b(done|there you go)[!.]? (it'?s|i'?ve|your)\b.*\b(open|sent|set|on|off|muted|playing|created)\b",
    re.I)
_THINK = re.compile(r"<think>.*?</think>\s*", re.S)


@dataclass
class ChatResult:
    text: str
    handoff: bool
    model: str = ""
    ms: float = 0.0
    usage: dict = field(default_factory=dict)       # prompt_tokens / completion_tokens (llama.cpp usage or timings)
    reason: str = ""                                # why it handed off


def system_prompt(cfg: Any, allow_handoff: bool = True) -> str:
    persona = (getattr(cfg, "data", {}) or {}).get("persona", {}) or {}
    style = _STYLE.get(str(persona.get("style", "funny")), _STYLE["funny"])
    return SYSTEM.format(name=persona.get("name", "Timmy"), style=style,
                         handoff=HANDOFF_RULE if allow_handoff else "")


def claims_action(text: str) -> bool:
    return bool(_CLAIM.search(text.strip()))


def strip_think(text: str) -> str:
    """Drop reasoning-tag leakage (measured 2026-12-21: a chat reply came back as "That's 40! … </think>240
    divided by 6 is 40."). Keep what follows the last </think>; drop any <think>…</think> block and stray tags."""
    t = re.sub(r"<think>.*?</think>", " ", text or "", flags=re.S)
    if "</think>" in t:
        after = t.rsplit("</think>", 1)[1].strip()
        t = after or t.replace("</think>", " ")
    return re.sub(r"</?think>", " ", t).strip()


def trim_words(text: str, limit: int = MAX_WORDS) -> str:
    """Cut to about `limit` words, at a sentence end when there is one."""
    text = strip_think(text)
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    cut = " ".join(words[:limit])
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[: end + 1] if end > len(cut) // 2 else cut.rstrip(",;: ") + "…").strip()


def _usage(r: dict) -> dict:
    u = dict(r.get("usage") or {})
    t = r.get("timings") or {}
    out = {"prompt_tokens": u.get("prompt_tokens", t.get("prompt_n")),
           "completion_tokens": u.get("completion_tokens", t.get("predicted_n"))}
    if t:
        out["timings"] = {k: t[k] for k in ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "cache_n")
                          if k in t}
    return {k: v for k, v in out.items() if v is not None}


def _could_be_handoff(buf: str) -> bool:
    s = buf.lstrip()
    return HANDOFF.startswith(s) or s.startswith(HANDOFF)


async def chat_reply(cfg: Any, manager: Any, backend: Any, text: str, history: list[dict] | None = None, *,
                     on_token: Callable[[str], None] | None = None, max_words: int = MAX_WORDS,
                     history_turns: int = 6, allow_handoff: bool = True) -> ChatResult:
    """One persona reply. `history`: earlier {"role","content"} turns (the last few are used).

    `allow_handoff=False` leaves the [[DO]] rule out of the prompt. The session does that
    when a confident rule chose chat: measured 2026-12-21, the 1.7B chat model hands off
    plain chat (advice, jokes, how-to) far too often when it is told it may. A reply
    that claims an action is still handed off.

    With `on_token`, the reply streams; the first characters are held back until it's
    clear the reply isn't the hand-off marker, so `[[DO]]` never reaches the user.
    """
    from .cli import chat_body   # lazy: cli imports the agent, which imports a lot
    model = await manager.ensure("chat")
    msgs = [{"role": "system", "content": system_prompt(cfg, allow_handoff)}]
    msgs += [m for m in (history or [])[-2 * history_turns:] if m.get("role") in ("user", "assistant")]
    msgs.append({"role": "user", "content": text})
    body = chat_body(cfg, model, msgs, False, max_tokens=220)
    t0 = time.monotonic()
    usage: dict = {}
    async with manager.use(model):
        if on_token is not None and getattr(backend, "streams", hasattr(backend, "chat_stream")):
            body["stream_options"] = {"include_usage": True}
            parts: list[str] = []
            held, decided = "", False
            async for chunk in backend.chat_stream(model, body):
                if chunk.get("usage") or chunk.get("timings"):
                    usage = _usage(chunk) or usage
                for ch in chunk.get("choices") or []:
                    delta = (ch.get("delta") or {}).get("content") or ""
                    if not delta:
                        continue
                    parts.append(delta)
                    if decided:
                        on_token(delta)
                        continue
                    held += delta
                    if not _could_be_handoff(held):
                        decided = True
                        on_token(held)
                        held = ""
            raw = "".join(parts)
        else:
            r = await backend.chat(model, body)
            usage = _usage(r)
            raw = ((r.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    ms = (time.monotonic() - t0) * 1000
    reply = _THINK.sub("", raw).strip()
    if HANDOFF in reply or reply.strip("[] .") == "DO":
        return ChatResult("", True, model, ms, usage, "the chat model asked for the tool side ([[DO]])")
    if claims_action(reply):
        return ChatResult("", True, model, ms, usage, "the chat model claimed to have done something")
    return ChatResult(trim_words(reply, max_words), False, model, ms, usage)
