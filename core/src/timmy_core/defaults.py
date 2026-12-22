"""The user's default apps: which app Timmy uses for which job, and names that stand for an app or a link.

Settings → Default apps in Timmy.app writes ``~/.timmy/defaults.json``; the core reads it again for every request,
so a change counts at once. Nothing else writes it: the agent can neither read nor change the file (safety/policy.py).

    {"calendar": "ledger", "claude": "chat", "links": "Zen", "notes": "Trilium Notes",
     "names": {"homework site": "https://example.com", "my game": "Steam"}}

A job that isn't in the file uses the Mac's own app.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

FILE = "defaults.json"
LEDGER = "Ledger"
MAX_NAMES = 50
# These can run code or open any file, so a name can't stand for one.
_BAD_SCHEMES = {"file", "javascript", "data", "vbscript", "about", "blob", "x-apple.systempreferences"}


@dataclass(frozen=True)
class Job:
    app: str                   # the Mac's own app
    words: tuple[str, ...]     # "open my <word>"
    skill: str | None = None   # the skill drawer that only works with the Mac's own app
    request: str = ""          # wording that is about this job


JOBS: dict[str, Job] = {
    "notes": Job("Notes", ("notes", "notes app", "note app"), "apple-notes",
                 r"\b(make|take|add|write|create|open|check|find|read|search)\b.*\bnotes?\b(?!\s+(file|folder))|\bmy notes\b"),
    "email": Job("Mail", ("mail", "email", "e-mail", "emails", "inbox", "mail app", "email app"), "mail-read",
                 r"\b(e-?mails?|inbox|mail app|unread mail)\b"),
    "todo": Job("Reminders", ("reminders", "to-do list", "todo list", "to do list", "to-dos", "todo app", "to-do app"),
                "reminders", r"\b(remind me|reminders?|to-?\s?do (list|app))\b"),
    "messages": Job("Messages", ("messages", "texts", "messages app"), "messages",
                    r"\b(text|imessage|message)\s+(my\s+)?(mom|mum|dad|\w+)\b|\bmy (texts|messages)\b"),
    "music": Job("Music", ("music", "music app"), None,
                 r"\b(play|pause|resume|skip|shuffle)\b.*\b(music|songs?|tracks?|albums?|playlists?)\b|\bmusic\b|\bplaylist\b"),
}
CLAUDE_PLACES = ("chat", "code", "cowork")


def _clean(s: Any, n: int) -> str:
    return " ".join(str(s).split())[:n] if isinstance(s, str) else ""


def link_ok(target: str) -> bool:
    """A web address, or another app's own link (spotify:…, ledger://…)."""
    m = re.match(r"([a-z][a-z0-9+.-]*):", target, re.I)
    if not m or m.group(1).lower() in _BAD_SCHEMES or re.search(r"\s", target):
        return False
    return bool(urlparse(target).netloc) if m.group(1).lower() in ("http", "https") else len(target) > len(m.group(0))


def is_link(target: str) -> bool:
    return bool(re.match(r"[a-z][a-z0-9+.-]*:", target, re.I))


@dataclass
class Defaults:
    calendar: str = "apple"                      # apple | ledger
    claude: str = "chat"                         # where "tell Claude …" goes: chat | code | cowork
    links: str = ""                              # the browser for links; "" = the Mac's default browser
    apps: dict[str, str] = field(default_factory=dict)     # job -> app, only where it isn't the Mac's own
    names: dict[str, str] = field(default_factory=dict)    # lower-case name -> app or link

    @classmethod
    def load(cls, home: Path | str | None) -> "Defaults":
        """A missing or broken file means the standard apps: a bad setting must not stop Timmy."""
        file = Path(home or "~/.timmy").expanduser() / FILE
        if ("PYTEST_CURRENT_TEST" in os.environ or "TIMMY_STANDARD_APPS" in os.environ) and file == Path("~/.timmy").expanduser() / FILE:
            return cls()         # tests and evals don't depend on what this user has set
        try:
            raw = json.loads(file.read_text("utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        d = cls()
        if raw.get("calendar") == "ledger":
            d.calendar = "ledger"
        if raw.get("claude") in CLAUDE_PLACES:
            d.claude = raw["claude"]
        d.links = _app_name(raw.get("links"))
        for job, j in JOBS.items():
            app = _app_name(raw.get(job))
            if app and app.casefold() != j.app.casefold():
                d.apps[job] = app
        names = raw.get("names")
        for k, v in list(names.items())[:MAX_NAMES] if isinstance(names, dict) else []:
            name, target = _clean(k, 40).casefold(), _clean(v, 500)
            if len(name) >= 2 and target and (link_ok(target) if is_link(target) else _app_name(target)):
                d.names[name] = target
        return d

    # ---------- looking things up ----------
    def resolve(self, name: str, request: str = "") -> str:
        """What "open <name>" should open: an app name or a link. "Apple Notes" always means Apple's app."""
        key = re.sub(r"^(?:my|the)\s+", "", " ".join(name.split()).casefold())
        key = re.sub(r"\.app$", "", key)
        if key in self.names:
            return self.names[key]
        if key.startswith("apple ") or re.search(rf"\bapple('s)?\s+{re.escape(key)}\b", request, re.I):
            base = key.removeprefix("apple ")
            return "Calendar" if base == "calendar" else next((j.app for j in JOBS.values() if base in j.words), name)
        if self.calendar == "ledger" and key in ("calendar", "calendar app", "schedule", "agenda"):
            return LEDGER
        for job, app in self.apps.items():
            if key in JOBS[job].words:
                return app
        return name

    def opens(self, request: str) -> str | None:
        """The name in "open <name>", if that is the whole request and the user set what it stands for."""
        m = _OPEN.fullmatch(" ".join(request.split()))
        if not m:
            return None
        name = m.group(1)
        for n in (name, re.sub(r"\s+(app|site|website|page)$", "", name, flags=re.I)):
            if self.resolve(n, request) != n:
                return n
        return None

    def swaps(self, request: str) -> dict[str, str]:
        """Skill drawers that don't fit this request, because the user does that job in another app: skill -> app."""
        out = {}
        for job, app in self.apps.items():
            j = JOBS[job]
            if j.skill and not re.search(rf"\bapple('s)?\s+{re.escape(j.app)}\b", request, re.I):
                out[j.skill] = app
        return out

    def apps_for(self, request: str) -> list[str]:
        """The user's own apps for what this request is about."""
        return [app for job, app in self.apps.items() if re.search(JOBS[job].request, request, re.I)
                and not re.search(rf"\bapple('s)?\s+{re.escape(JOBS[job].app)}\b", request, re.I)]

    def prompt_line(self, request: str) -> str:
        """One line for the system prompt, only about what this request mentions."""
        bits = [f"{job} = {app}" for job, app in self.apps.items() if app in self.apps_for(request)]
        bits += [f"“{n}” = {t}" for n, t in self.names.items()
                 if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", request, re.I)][:5]
        return ("- The user's own choices, use these: " + "; ".join(bits) + ". (open_app takes these names.)\n") if bits else ""


_OPEN = re.compile(r"(?:(?:can|could) you )?(?:please )?(?:open|launch|show me|go to|bring up|pull up)(?: up)? "
                   r"((?:my |the )?[^,.;:?!]{2,40}?)(?: please)?[.!?]?", re.I)


def _app_name(v: Any) -> str:
    s = re.sub(r"\.app$", "", _clean(v, 80))
    return s if s and re.fullmatch(r"[\w .&+'’()-]+", s) and not s.startswith("-") else ""


# ---------- "tell Claude …" ----------

_TELL = re.compile(r"(?:hey )?(?:timmy,? )?(?:(?:can|could) you )?(?:please )?(tell|ask|message)\s+claude"
                   r"(?:\s+(code|cowork|chat))?\s*[,:]?\s+(.+)", re.I | re.S)
# The words after it need work first (look something up, or "that" from before), so the model has to do it.
_NEEDS_WORK = re.compile(r"^(?:this|that|it|the same)[.!?]?$|\b(?:then|after(?:wards| that)?)\b|"
                         r"\bmy (?:calendar|schedule|e-?mails?|inbox|clipboard|screen|battery|reminders?|notes?|messages?)\b|"
                         r"\b(?:on|from) (?:the|my) (?:screen|clipboard|page)\b|\bwhat i (?:just )?copied\b|"
                         r"\bthis (?:web ?)?(?:page|site|article|video|screen|window|file|document|pdf|e-?mail|picture|image)\b|"
                         r"\bwhat you (?:just )?(?:found|said|did)\b|\babout (?:this|that|it)\b|"
                         r"(?:^|\s)(?:~|/\w+)/\S+", re.I)


def for_claude(request: str) -> tuple[str, str | None] | None:
    """"Tell Claude to fix the tests" -> ("Fix the tests", None). None if it isn't that, or needs work first."""
    m = _TELL.fullmatch(request.strip())
    if not m:
        return None
    verb, place, text = m.group(1).lower(), m.group(2), m.group(3).strip()
    if _NEEDS_WORK.search(text):
        return None
    if verb == "tell" and re.match(r"(?:about|what|who|where|when|how|the)\b", text, re.I):
        return None          # "tell Claude what's due tomorrow": Timmy has to find that out
    text = re.sub(r"^(?:to|that)\s+", "", text, flags=re.I)
    return (text[:1].upper() + text[1:], place.lower() if place else None) if len(text) > 1 else None
