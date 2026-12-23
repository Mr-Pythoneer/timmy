"""Small things several bridges need: finding what the user named, HTML to text, times, opening a link."""
from __future__ import annotations

import datetime as dt
import html
import json
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from .lib import BridgeError, run

LIKE_WORDS = "json_each(?)"      # sqlite: one row per word of like_words()


def _norm(s: str) -> str:
    return " ".join(str(s).casefold().split())


def pick(said: str, options: Iterable[tuple[str, str, Any]], what: str) -> Any:
    """The one of (id, name, value) the user means: its id, its name, or words only its name has."""
    options, want = list(options), _norm(said)
    if not options:
        raise BridgeError(f"There is no {what}.")
    if not want:
        raise BridgeError(f"Say which {what}.")
    for test in (lambda i, n: want == _norm(i), lambda i, n: want == _norm(n), lambda i, n: want in _norm(n),
                 lambda i, n: all(w in _norm(n) for w in want.split())):
        hits = [o for o in options if test(o[0], o[1])]
        if len(hits) == 1:
            return hits[0][2]
        if hits:
            raise BridgeError(f"Which {what}? Use the id: " + "; ".join(f"{n} [{i}]" for i, n, _ in hits[:12]))
    raise BridgeError(f"No {what} is called {str(said)[:80]!r}. There are: " + "; ".join(n for _, n, _ in options[:15])
                      + ("; …" if len(options) > 15 else ""))


def plain(markup: str) -> str:
    """HTML to text."""
    t = re.sub(r"(?is)<(script|style)\b.*?</\1>|<!--.*?-->", " ", str(markup))
    t = re.sub(r"(?i)<li\b[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)<br\s*/?>|</(p|div|h[1-6]|tr|ul|ol|blockquote|pre)>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t)).replace("\xa0", " ")
    return re.sub(r"\s*\n\s*", "\n", re.sub(r"[ \t]+", " ", t)).strip()


def has_words(text: str, in_: str) -> bool:
    low = _norm(in_)
    return all(w in low for w in _norm(text).split())


def around(text: str, full: str, width: int = 160) -> str:
    """The place in `full` where the first word of `text` is."""
    flat = " ".join(full.split())
    at = max(0, flat.casefold().find((_norm(text).split() or [""])[0]) - width // 3)
    return ("…" if at else "") + flat[at:at + width] + ("…" if at + width < len(flat) else "")


def like_words(text: str) -> str:
    """The parameter for LIKE_WORDS: each word as a pattern for `like … escape '\\'`."""
    words = str(text).split()[:8]
    if not words:
        raise BridgeError("Say what to look for.")
    return json.dumps(["%" + re.sub(r"([\\%_])", r"\\\1", w) + "%" for w in words])


def when(t: float | dt.datetime) -> str:
    d = t if isinstance(t, dt.datetime) else dt.datetime.fromtimestamp(t)
    return f"{d:%a %b} {d.day}{'' if d.year == dt.date.today().year else f' {d.year}'}, {clock(d)}"


def clock(d: dt.datetime) -> str:
    return d.strftime("%I:%M %p").lstrip("0")


def iso(text: str) -> dt.datetime:
    """An ISO time like 2026-12-24T01:00:00Z, as this Mac's local time."""
    return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def day_of(text: str) -> dt.date:
    t, today = _norm(text) or "today", dt.date.today()
    if t in ("today", "tomorrow", "yesterday"):
        return today + dt.timedelta(days={"today": 0, "tomorrow": 1, "yesterday": -1}[t])
    names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    hit = [i for i, d in enumerate(names) if len(t) >= 3 and d.startswith(t.removeprefix("next "))]
    if len(hit) == 1:
        return today + dt.timedelta(days=(hit[0] - today.weekday()) % 7 or (7 if t.startswith("next ") else 0))
    try:
        return dt.date.fromisoformat(t)
    except ValueError:
        raise BridgeError("day is today, tomorrow, a weekday, or a date like 2026-12-24.") from None


# ---------------------------------------------------------------- the browsers
def web_address(url: str) -> str:
    """Only ordinary web addresses: no javascript:, file:, app links, or addresses with a name and password in them."""
    url = str(url).strip()
    if re.fullmatch(r"[\w-]+(\.[\w-]+)+([/?#]\S*)?", url):
        url = "https://" + url
    try:
        u = urlsplit(url)
        ok = u.scheme in ("http", "https") and u.hostname and "@" not in u.netloc
    except ValueError:
        ok = False
    if not ok or len(url) > 2000 or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise BridgeError("That isn't a web address this can open. It has to start with http:// or https://.")
    return url


def words_for_tab(text: str) -> str:
    if not str(text).strip():
        raise BridgeError("Say which tab: a piece of its title or address.")
    return str(text).strip()


def open_link(url: str, app: Path | None = None) -> None:
    """In the background. With `app`: in that app, and only that copy of it."""
    run(["/usr/bin/open", "-g", *(["-a", app] if app else []), url], timeout=20)


# ---------------------------------------------------------------- Tax Collector's task list, which Ledger shows too
def owed() -> list[dict]:
    """The assignments that still have to be handed in, soonest first: id, course, title, due, task (all of it)."""
    try:
        tasks = json.loads(Path("~/Library/Application Support/TaxCollector/tasks.json").expanduser().read_text("utf-8"))
    except FileNotFoundError:
        raise BridgeError("Tax Collector has no tasks yet.") from None
    except (OSError, ValueError) as e:
        raise BridgeError(f"Couldn't read Tax Collector's tasks: {e}") from None
    out = []
    for t in tasks:
        try:
            if "pending" not in t["status"]:
                continue
            course, title = "", html.unescape(t["title"])
            if "manual" not in t["source"] and ": " in title:      # imported ones are "Course - Section: Title"
                course, title = title.split(": ", 1)
                course = re.sub(r"\s*-\s+.*$", "", course).strip()
            out.append({"id": t["id"].lower(), "course": course, "title": title.strip(), "due": iso(t["dueDate"]), "task": t})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return sorted(out, key=lambda t: t["due"])


def owed_line(t: dict) -> str:
    late = " LATE" if t["due"] < dt.datetime.now() else ""
    return f"- {t['title']}{' (' + t['course'] + ')' if t['course'] else ''}: due {when(t['due'])}{late}"


def pick_owed(said: str) -> dict:
    return pick(said, [(t["id"], f"{t['course']} {t['title']}".strip(), t) for t in owed()], "open assignment")
