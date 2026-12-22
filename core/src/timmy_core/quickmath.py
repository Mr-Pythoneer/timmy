"""Plain arithmetic, worked out by code.

Measured 2026-12-22 (soak-live): the small chat model said three times that 17% of 2350 is 400.5. It is 399.5. So a
request that is nothing but a calculation never reaches a model. That is also faster: no model has to load.

Strict on purpose. Anything with a word it doesn't know returns None and takes the normal way.
"""
from __future__ import annotations

import re
from decimal import Decimal, DivisionByZero, InvalidOperation, localcontext

_LEAD = re.compile(r"^(?:(?:hey|hi|ok|okay)\s+)?(?:timmy\s*,?\s+)?(?:(?:can|could)\s+you\s+)?(?:please\s+)?"
                   r"(?:what(?:'s|s|\s+is|\s+does)|how\s+much\s+is|calculate|compute|work\s+out|tell\s+me)?\s*", re.I)
_TAIL = re.compile(r"\s*(?:equals?|make|please|=)?\s*[?.!=]*\s*$", re.I)
_NUM = r"\d+(?:\.\d+)?"
_WORDS = [(r"\b(?:to\s+the\s+power\s+of|to\s+the\s+power)\b", "^"), (r"\bsquared\b", "^2"), (r"\bcubed\b", "^3"),
          (r"\b(?:multiplied\s+by|times)\b", "*"), (r"\b(?:divided\s+by|over)\b", "/"), (r"\bplus\b", "+"),
          (r"\bminus\b", "-"), (r"[×·]", "*"), (r"÷", "/"), (r"[−–]", "-"), (r"\*\*", "^"),
          (rf"(?<=[\d)])\s*x\s*(?=[\d(])", "*")]
_TOKEN = re.compile(rf"\s*({_NUM}|[-+*/^()])")


def _expression(text: str) -> str | None:
    t = _TAIL.sub("", _LEAD.sub("", text.strip().replace("\u2019", "'"), count=1), count=1)
    if len(t) > 200 or re.search(r"\d,(?!\d{3}(?!\d))", t):
        return None
    t = re.sub(r"(?<=\d),(?=\d{3})", "", t)
    # "20% of 50 plus 10" is (20% of 50) plus 10
    t = re.sub(rf"({_NUM})\s*(?:%|percent)\s+of\s+({_NUM}(?![\d.])|\([^()]*\))", r"(\2*\1/100)", t, flags=re.I)
    for a, b in _WORDS:
        t = re.sub(a, b, t, flags=re.I)
    t = t.strip()
    if not re.fullmatch(r"[\d\s.+*/^()-]+", t) or not re.search(r"[\d)]\s*[-+*/^]\s*[\d(-]", t):
        return None
    if re.fullmatch(r"\d{1,4}/\d{1,2}/\d{2,4}", t):       # a date, whatever is asked about it
        return None
    # without a question around it, "12/22/2026", "555-0142" or "3-4" is a date, a number or a score, not a sum
    if re.fullmatch(r"\d+([-/]\d+)+", t) and not re.search(r"what|how\s+much|calculate|compute|work\s+out|=", text, re.I):
        return None
    return t


def _tokens(s: str) -> list[str] | None:
    out, i = [], 0
    s = s.rstrip()
    while i < len(s):
        m = _TOKEN.match(s, i)
        if not m:
            return None
        out.append(m.group(1))
        i = m.end()
    return out


class _Parser:
    def __init__(self, toks: list[str]):
        self.t, self.i = toks, 0

    def peek(self) -> str | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self) -> str:
        if self.i >= len(self.t):
            raise ValueError("it ends too early")
        self.i += 1
        return self.t[self.i - 1]

    def sum(self) -> Decimal:
        v = self.product()
        while self.peek() in ("+", "-"):
            v = v + self.product() if self.next() == "+" else v - self.product()
        return v

    def product(self) -> Decimal:
        v = self.unary()
        while self.peek() in ("*", "/"):
            v = v * self.unary() if self.next() == "*" else v / self.unary()
        return v

    def unary(self) -> Decimal:
        if self.peek() == "-":
            self.next()
            return -self.unary()
        return self.power()

    def power(self) -> Decimal:
        v = self.atom()
        if self.peek() == "^":
            self.next()
            e = self.unary()
            if abs(e) > 100 or e != int(e) or abs(v) > 10 ** 12:
                raise ValueError("too big")
            return v ** int(e)
        return v

    def atom(self) -> Decimal:
        t = self.next()
        if t == "(":
            v = self.sum()
            if self.next() != ")":
                raise ValueError("a bracket is missing")
            return v
        if not re.fullmatch(_NUM, t):
            raise ValueError(t)
        return Decimal(t)


def _show(v: Decimal) -> tuple[str, bool]:
    """The number for people, and whether it had to be rounded."""
    if abs(v) >= Decimal(10) ** 21:
        raise ValueError("too big to read")
    r = round(v, 6) if v == 0 or abs(v) >= Decimal("0.01") else +Decimal(f"{v:.4g}")
    s = f"{r:,f}"
    return (s.rstrip("0").rstrip(".") if "." in s else s), r != v


# seconds in each. Months and years are left out: they don't have one length.
_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
_HOW_MANY = re.compile(rf"how\s+many\s+({'|'.join(_UNITS)})s?\s+(?:are\s+)?(?:there\s+)?(?:are\s+)?in\s+(a|an|one|{_NUM})\s+"
                       rf"({'|'.join(_UNITS)})s?\s*[?.!]*", re.I)


def _time_units(text: str) -> str | None:
    """"how many seconds are in a week": the chat model said 1,728,000."""
    m = _HOW_MANY.fullmatch(re.sub(r"^(?:hey\s+)?timmy\s*,?\s+", "", text.strip(), flags=re.I))
    if not m:
        return None
    small, n, big = m.group(1).lower(), m.group(2).lower(), m.group(3).lower()
    return f"({n if n[0].isdigit() else 1}*{_UNITS[big]})/{_UNITS[small]}"


def quick_math(text: str) -> str | None:
    """The answer to a request that is only arithmetic, else None."""
    e = _time_units(text or "") or _expression(text or "")
    toks = _tokens(e) if e else None
    if not toks:
        return None
    try:
        with localcontext() as c:
            c.prec = 40
            p = _Parser(toks)
            v = p.sum()
            if p.peek() is not None:
                return None
            s, rounded = _show(v)
    except (DivisionByZero, InvalidOperation) as err:
        return "You can't divide by zero. I tried once and it was awkward." if isinstance(err, DivisionByZero) else None
    except (ValueError, RecursionError, OverflowError):
        return None
    return f"That's about {s}." if rounded else f"That's {s}."


__all__ = ["quick_math"]
