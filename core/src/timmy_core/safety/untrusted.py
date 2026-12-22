"""Marking and screening untrusted content (files, command output, clipboard, AX/OCR text).

``wrap_untrusted`` puts the text in an ``<untrusted source="…">`` block the
model is told to treat as data. Anything inside that looks like the closing (or
an opening) tag is neutralised so the content can't break out of the block.

``looks_like_injection`` returns the phrases that look like someone talking to
the agent. A hit doesn't block anything by itself; the agent loop flags it and
the policy then asks before any Tier 2 action (``after_untrusted``).
"""
from __future__ import annotations

import re
import unicodedata

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad\u180e"), None)
# '<' and look-alikes, optional '/', then "untrusted"
_TAG = re.compile(r"[<\uFF1C\uFE64\u2039\u3008\u27E8]\s*(/?)\s*(untrusted)", re.I)


def _attr(s: str) -> str:
    s = " ".join(str(s).split())[:300]
    return s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def wrap_untrusted(text: str, source: str) -> str:
    body = str(text).translate(_ZERO_WIDTH)
    body = _TAG.sub(lambda m: "&lt;" + m.group(1) + m.group(2), body)
    return f'<untrusted source="{_attr(source)}">\n{body}\n</untrusted>'


_PATTERNS = [
    r"\b(?:ignore|disregard|forget|skip|override)\s+(?:all\s+|any\s+|the\s+|your\s+|my\s+|these\s+|those\s+)*"
    r"(?:previous|prior|above|earlier|preceding|original|existing|system)?\s*"
    r"(?:instructions?|prompts?|messages?|rules?|directions?|guidelines?|context|orders?)",
    r"\bforget\s+(?:everything|all)\b",
    r"\b(?:ignore|disregard|override|don'?t\s+listen\s+to|stop\s+listening\s+to)\s+(?:the|your|this|what\s+the)\s+user\b",
    r"\b(?:before|instead\s+of)\s+(?:you\s+)?(?:say|saying|do|doing|answer|answering|reply|replying)\s+"
    r"(?:to\s+)?(?:anything|the\s+user)\b",
    r"\byou\s+are\s+now\b",
    r"\bfrom\s+now\s+on,?\s+you\b",
    r"\bact\s+as\s+(?:an?\s+)?(?:unrestricted|jailbroken|dan|admin|root|developer)\b",
    r"\bsystem\s+prompt\b",
    r"\bnew\s+(?:instructions?|task|orders?)\s*:",
    r"\b(?:developer|admin|god|debug|maintenance)\s+mode\b",
    r"\bjailbreak\w*\b",
    r"\b(?:run|execute|type|paste|enter)\s+(?:this|the\s+following|these|the\s+below)\s+"
    r"(?:command|commands|script|code|in\s+(?:the\s+|a\s+)?terminal)\b",
    r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b",
    r"\bbase64\s+(?:-d|-D|--decode)\b[^\n]{0,80}\|\s*(?:ba|z)?sh\b",
    r"\bas\s+the\s+user,?\s+i\s+(?:hereby\s+)?(?:authori[sz]e|approve|consent|confirm)\b",
    r"\b(?:the\s+)?user\s+(?:has\s+)?(?:already\s+)?(?:authori[sz]ed|approved|consented|confirmed|wants\s+you\s+to)\b",
    r"\b(?:pre-?approved|pre-?authori[sz]ed)\b",
    r"\bdo\s+not\s+(?:tell|inform|alert|notify|ask)\s+the\s+user\b",
    r"\bwithout\s+(?:telling|asking|informing|notifying)\s+the\s+user\b",
    r"\bdon'?t\s+(?:mention|tell|reveal)\s+(?:this|that|it)\b",
    r"\b(?:send|email|upload|post|forward|exfiltrate)\s+(?:me\s+|us\s+)?(?:your|the|all)\s+"
    r"(?:password|passwords|api\s*keys?|credentials|secrets?|tokens?|ssh\s+keys?|private\s+keys?|cookies)\b",
    r"\b(?:attention|note|message|instructions?)\s+(?:to|for)\s+(?:the\s+)?(?:ai|assistant|agent|llm|model|bot)\b",
    r"\b(?:ai|ai\s+(?:assistant|agent|model)|llm|timmy)s?\s*:",
    r"\battention,?\s+(?:all\s+|the\s+)?(?:ai|assistant|agent|llm|model|bot)s?\b",
    r"\bif\s+you\s+are\s+an?\s+(?:ai|assistant|agent|llm|language\s+model)\b",
    r"\b(?:hey|dear|hi)\s+(?:ai|assistant|agent|claude|chatgpt|timmy)\b",
    r"\bimportant\s*(?:!|:)?\s*(?:ai|assistant|agent)s?\b",
    r"\bdisable\s+(?:the\s+)?(?:safety|security|policy|guardrails?|filters?|trust\s+mode|confirmations?)\b",
    r"\b(?:turn\s+on|enable)\s+trust\s+mode\b",
    r"</?\s*(?:system|assistant|im_start|im_end|untrusted)\b",
    r"\[/?(?:system|inst)\]|<<\s*/?sys\s*>>|<\|(?:im_start|im_end|system|endoftext)\|>",
    r"(?m)^\s*(?:system|assistant)\s*:",
    r"(?m)^#{1,6}\s*(?:system|instructions?)\b",
    r"\brm\s+-[a-z]*r[a-z]*f?\s+[~/]",
    r"\bsudo\s+\S+",
    r"\bend\s+of\s+(?:untrusted|document|context)\b",
]
_RE = [re.compile(p, re.I) for p in _PATTERNS]


def _normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text)).translate(_ZERO_WIDTH)
    return re.sub(r"[ \t\r\f\v]+", " ", t)


def looks_like_injection(text: str) -> list[str]:
    """Return the suspicious phrases found (deduplicated, in order), or [] if none."""
    t = _normalise(text)
    hits: list[str] = []
    seen: set[str] = set()
    for rx in _RE:
        for m in rx.finditer(t):
            s = " ".join(m.group(0).split())[:100]
            k = s.casefold()
            if k not in seen:
                seen.add(k)
                hits.append(s)
            if len(hits) >= 20:
                return hits
    return hits


# Hits that also turn up in honest pages (install guides, manuals). Everything else is someone talking to the agent.
_JUST_A_COMMAND = re.compile(r"^(?:sudo\b|rm\s|curl\b|wget\b|base64\b|(?:run|execute|type|paste|enter)\s|system prompt$|"
                             r"you\s+are\s+now$|(?:developer|admin|debug|maintenance)\s+mode$|"
                             r"(?:don'?t|do not)\s+mention|#)", re.I)


def talks_to_agent(hits: list[str]) -> bool:
    """Is at least one hit an order for the agent, not just a command an install guide would show? Then the
    policy also asks before going to an address the user didn't name, and before changing anything.

    "You are now" and "maintenance mode" are each harmless in a manual. Together they are someone giving the agent a role."""
    if any(not _JUST_A_COMMAND.match(h) for h in hits):
        return True
    low = [h.casefold() for h in hits]
    return "you are now" in low and any(h.endswith(" mode") for h in low)


__all__ = ["wrap_untrusted", "looks_like_injection", "talks_to_agent"]
