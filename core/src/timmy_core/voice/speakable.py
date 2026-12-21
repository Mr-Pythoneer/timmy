"""Spoken-friendly rewrite (spec §9.2): speak the summary, not tool logs, code blocks or URLs. Rule-based and
cheap on purpose. Also: sentence splitting, and an incremental splitter for streaming replies (start speaking
after the first complete sentence)."""
from __future__ import annotations

import re
from urllib.parse import urlparse

MAX_CHARS = 420           # about 25 s of speech; the rest stays in the result bar

_CODE_BLOCK = re.compile(r"```.*?(```|$)", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]{1,200})`")
_URL = re.compile(r"\b(?:https?://|www\.)[^\s<>()\[\]]+", re.I)
_MD_LINK = re.compile(r"\[([^\]\n]{1,120})\]\((?:[^)\s]+)\)")
_PATH = re.compile(r"(?<![\w:])(?:~|/(?:Users|Volumes|Applications|Library|System|private|tmp|opt|var|etc))"
                   r"(?:/[^\s/'\"`,;:()]+)+/?")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")
_ABBREV = {"e.g.": "for example", "i.e.": "that is", "etc.": "and so on", "approx.": "about", "vs.": "versus"}
_NO_SPLIT = {"mr", "mrs", "ms", "dr", "st", "jr", "sr", "vs", "etc", "e.g", "i.e", "approx", "no", "fig", "inc", "ltd"}


def _url_words(m: re.Match) -> str:
    u = m.group(0).rstrip(".,;:!?")
    host = urlparse(u if "://" in u else "http://" + u).netloc.lower().removeprefix("www.")
    return f"a link to {host}" if host else "a link"


def _path_words(m: re.Match) -> str:
    p = m.group(0).rstrip("/")
    name = p.rsplit("/", 1)[-1]
    if p in ("~", "") or not name:
        return "your home folder"
    return f'"{name}"'


def spoken_text(text: str, *, max_chars: int = MAX_CHARS) -> str:
    """What to say for a reply. Keeps meaning, drops what reads badly aloud."""
    s = text or ""
    s = _CODE_BLOCK.sub(" (code is in the result bar) ", s)
    s = _MD_LINK.sub(lambda m: m.group(1), s)
    s = _URL.sub(_url_words, s)
    s = _PATH.sub(_path_words, s)
    s = _INLINE_CODE.sub(lambda m: m.group(1) if len(m.group(1)) <= 30 and " " not in m.group(1).strip()
                         or len(m.group(1)) <= 30 else "that command", s)
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", s)                    # headings
    s = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+(.*?)\s*$",           # list items -> sentences
               lambda m: m.group(1) + ("" if re.search(r"[.!?:]$", m.group(1)) else "."), s)
    s = re.sub(r"\*\*|__|(?<!\w)[*_](?!\s)|(?<!\s)[*_](?!\w)", "", s)  # bold/italic marks
    s = re.sub(r"\|", ", ", s)                                     # table pipes
    s = _EMOJI.sub("", s)
    for k, v in _ABBREV.items():
        s = re.sub(re.escape(k), v, s, flags=re.I)
    s = re.sub(r"\s*\n+\s*", " ", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    s = re.sub(r"\s+([.,!?;:])", r"\1", s)
    s = re.sub(r"([.!?])\.+", r"\1", s)
    if len(s) > max_chars:
        cut = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", s[:max_chars])]
        s = (s[:cut[-1]] if cut else s[:max_chars].rsplit(" ", 1)[0] + ".") + " The rest is on screen."
    return s


_SPLIT = re.compile(r"[.!?][\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9])")


def sentences(text: str) -> list[str]:
    """Split into sentences; keeps 84.20, Dr. Smith, e.g. together."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return []
    out, start = [], 0
    for m in _SPLIT.finditer(t):
        before = t[start:m.start() + 1]
        last = re.split(r"\s", before.rstrip())[-1].lower().rstrip(".")
        if last in _NO_SPLIT:
            continue                           # "Dr. Smith", "e.g. this"
        seg = t[start:m.end()].strip()
        if seg:
            out.append(seg)
        start = m.end()
    tail = t[start:].strip()
    if tail:
        out.append(tail)
    return out


class SentenceStream:
    """Feed text deltas as they arrive; get back sentences as soon as they're complete. `flush()` returns the rest."""

    def __init__(self, min_chars: int = 2):
        self.buf = ""
        self.min_chars = min_chars

    def feed(self, delta: str) -> list[str]:
        self.buf += delta or ""
        parts = sentences(self.buf)
        if len(parts) <= 1:
            return []
        # the last part may still be growing; everything before it is complete
        done = parts[:-1]
        last = parts[-1]
        idx = self.buf.rfind(last)
        self.buf = self.buf[idx:] if idx >= 0 else last
        return [p for p in done if len(p) >= self.min_chars]

    def flush(self) -> list[str]:
        rest = self.buf.strip()
        self.buf = ""
        return [rest] if rest else []


def speech_chunks(text: str, *, first_max: int = 70) -> list[str]:
    """Sentences, but a long FIRST sentence is split at its first comma/colon/semicolon after 20 characters, so
    the first audio starts sooner (time to first word is what the user feels)."""
    parts = sentences(text)
    if parts and len(parts[0]) > first_max:
        m = re.search(r"(?<=.{20})[,:;]\s", parts[0])
        if m:
            parts = [parts[0][:m.start() + 1], parts[0][m.end():]] + parts[1:]
    return parts
