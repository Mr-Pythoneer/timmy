"""Open an obvious skill drawer before the model's first turn.

Measured 2026-12-21 (docs/measurements/2026-12-21-efficiency.md): when the model opens a drawer itself it
spends one whole model call on `activate_skill`, and the tool list then changes mid-request. Qwen3.5 is a
hybrid (recurrent + attention) model, so llama.cpp can't rewind its cache to the change and recomputes the
whole ~2,100-token prompt: about 15 s of full GPU for "what's my battery at?". Opening the drawer up front
costs neither.

Precision over recall: these patterns only fire on unambiguous wording. Anything else is left to the model,
which still has activate_skill and find_tools. Only built-in skills are ever pre-opened.
"""
from __future__ import annotations

import re

# skill name -> pattern on the request (case-insensitive). Keep them narrow.
TRIGGERS: dict[str, str] = {
    "system-info": r"\b(battery|charging|wi-?fi|ip address|disk space|free space|storage left|uptime|"
                   r"output volume|volume (level|at|set to|right now)|(what'?s|what is) (the|my) volume|how loud|"
                   r"(front(most)?|active) app|app (is |that'?s )?in front|computer name|macos version|dark mode on|memory pressure)\b|"
                   r"\b(most|my|all) (of )?(my |the )?(memory|ram|cpu)\b(?! (of|card|stick|foam|lane|match))|"
                   r"\bmy (mac|macbook|computer|laptop) (so |being |running |getting )?(slow|hot|loud|lagg\w+)\b",
    "mail-read": r"\b(e-?mails?(?!\s+(address|fields?|notifications?|settings?|template|\S+@))|inbox|"
                 r"unread (mail|messages?)|mail app)\b",
    "claude": r"\b(tell|ask|message|send|give)\s+(the\s+)?claude\b(?!\.ai)|\b(send|give|write)\b[^.?!]{0,80}\bto\s+claude\b(?!\.ai)",
    "messages": r"\b(text|imessage|sms)\s+(my\s+)?(?!(book|books|file|files|editor|box|field|messages?|size|"
                r"document|only|version|of|in|from|that|this|the|a|an)\b)\w+\s+(on|that|to|saying|and|i'?m|i'll|ill|"
                r"i will|about|back)\b|\bmessage\s+(my\s+)?(mom|mum|dad|\w+)\s+(that|to|saying)\b|"
                r"\btell (my\s+)?(mom|mum|dad|\w+) (i'?m|i'll|ill|i will|that)\b",
    "calendar": r"\bwhat('?s| is| (\w+ )?(do i have|have i got|am i doing))( coming up| up)? next\b(?! to\b)|\bwhat('?s| is| do i have) coming up\b|"
                r"\b(calendar|schedule (a|an|the|my)|meeting at|appointment|what'?s on (today|tomorrow|my day)|"
                r"(my|the) (next|first|last) (meeting|class|event)|am i (free|busy)|my (schedule|agenda|meetings|appointments)|do i have (any |a |an )?(meetings?|appointments?|events?|anything (on|scheduled|planned)))\b",
    "reminders": r"\b(remind me|reminders?|to-?do list)\b",
    "timers": r"\b(timers?|countdown)\b",
    "math": r"\b\d+(\.\d+)?\s*%\s*(of|tip)\b|\b(percent of|tip on|split \$?\d|sum of|add up|average of)\b|"
            r"\d\s*[*/×÷]\s*\d|\b\d+(\.\d+)?\s*[+-]\s*\d+(\.\d+)?\s*[+-]",
    "clipboard": r"\b(clipboard|what i copied|copy (it|this|that) to)\b",
    "window-management": r"\bwindows?\b.*\b(left|right|half|full ?screen|maximi[sz]e|minimi[sz]e|tile|resize)\b",
    "file-search": r"\b(find|where('?s| is)|locate|look for)\b.*\b(file|pdf|document|doc|book|textbook|"
                   r"photo|picture|spreadsheet|slides?|notes? file)\b",
    "apple-notes": r"\b(apple notes|in (my )?notes app|my notes about)\b",
    "shortcuts": r"\b(run|use) (the|my) .*shortcut\b",
}
_COMPILED = {k: re.compile(v, re.I) for k, v in TRIGGERS.items()}
# An e-mail that is a file on disk, or a word on a web page, isn't in the Mail app. "My todo list (todo.txt)" isn't in Reminders.
_NOT_IF = {"reminders": re.compile(r"\b[\w-]+\.(txt|md|csv|json|ya?ml|docx?|xlsx?|pages|numbers|rtf|pdf|html?)\b", re.I),
           "messages": re.compile(r"\b(tell|ask|message|text)\s+claude\b", re.I),
           "mail-read": re.compile(r"https?://|(?<!\w)(~|/\w+)/\S+\.\w", re.I)}
MAX_PREOPEN = 2
# Only with Ledger as the calendar: it also knows classes and assignments.
LEDGER_ASKS = re.compile(r"\b(homework|assignments?|classes|class schedule|ledger)\b|\b(next|first|last|which|what) class\b|"
                         r"\b(what'?s|what is|anything|is) due\b|\bdue (today|tonight|tomorrow|this week|next week|on \w+day|\w+day)\b", re.I)


def pick(request: str, available: set[str] | None = None) -> list[str]:
    """Skills to open before the first turn, most specific first (at most MAX_PREOPEN)."""
    hits = []
    for name, rx in _COMPILED.items():
        if available is not None and name not in available:
            continue
        m = rx.search(request or "")
        if m and not (name in _NOT_IF and _NOT_IF[name].search(request)):
            hits.append((m.start(), name))
    hits.sort()
    return [n for _, n in hits][:MAX_PREOPEN]


# App names that are also ordinary words: only "open Notes", "in Music", "the Photos app" count.
_COMMON = {"mail", "notes", "music", "photos", "messages", "calendar", "reminders", "maps", "news", "books",
           "preview", "clock", "weather", "home", "stocks", "freeform", "passwords", "contacts", "shortcuts", "tips",
           "podcasts", "tv", "games", "journal", "phone", "finder", "terminal", "console", "chess", "screenshot",
           "calculator", "dictionary", "stickies", "automator", "siri", "magnifier", "apps", "ice", "umbra", "steam",
           "anki", "zen", "arc", "claude", "discord", "kitty", "op auto clicker", "self service", "image capture",
           "font book", "photo booth", "digital color meter", "system information", "activity monitor"}
_VERB = r"(?:open|launch|start|quit|close|in|on|using|with|from|into|switch to)\s+(?:the\s+)?"


# Things people say without naming the app, for apps Timmy has a bridge to (timmy_core/bridges). Narrow, like TRIGGERS.
APP_ASKS = {k: re.compile(v, re.I) for k, v in {
    "app-music": r"\b(play|pause|skip|resume|stop|shuffle)\b[^.?!]{0,40}\b(song|music|track|playlist|album)\b(?!\s+(file|folder|video))|"
                 r"\bwhat (song|music|track)\b|\bwhat('?s| is) (this song|(this|the) (song|track) called)\b|^\s*(pause|next|skip) (song|track|it)\W*$",
    "app-dictionary": r"^\s*(please\s+)?define\s+(the word\s+)?[\w'-]+\W*$|\b(dictionary )?definition of (the word )?[\w'-]+\W*$|"
                      r"\bwhat does (the word )?[\"'“]?[\w-]+[\"'”]? mean\b",
    "app-maps": r"\b(directions|the way) (to|from)\b(?!.*\b(file|folder)\b)|\bon (the|a) map\b",
    "app-anki": r"\bflash ?cards?\b",
    "app-finder": r"\b(file|files|folder|folders|photo|photos|picture|pictures)\b[^.?!]{0,20}\bi('ve| have)? (just )?selected\b|\bselected (file|files|folder|items?)\b",
}.items()}


def pick_asks(request: str, drawers: dict[str, str]) -> list[str]:
    """At most one drawer for a request that means an app without naming it."""
    return [d for d, rx in APP_ASKS.items() if d in drawers and rx.search(request or "")][:1]


def pick_apps(request: str, drawers: dict[str, str], limit: int = 1) -> list[str]:
    """Drawers (app-<slug>) whose app the request names. ``drawers`` maps drawer name -> app display name."""
    text = request or ""
    hits = []
    for drawer, app in drawers.items():
        for a in _aliases(app.strip()):
            hit = _match(text, a)
            if hit is not None:
                # "launch Portal on Steam": the app after on/in/with is the one to use, whatever else has an app's name
                tool = re.search(rf"\b(on|in|with|using|from)\s+(the\s+|my\s+)?{re.escape(a)}\b", text, re.I) is not None
                hits.append((not tool, -len(app), hit, drawer))
                break
    hits.sort()
    return [h[-1] for h in hits][:limit]


_ALIASES = {"zoom.us": ["Zoom"], "Visual Studio Code": ["VS Code", "VSCode"], "Arduino IDE": ["Arduino"],
            "Trilium Notes": ["Trilium"], "Google Chrome": ["Chrome"], "System Settings": ["Settings"],
            "LibreOffice": ["Libre Office"], "Prism Launcher": ["Prism", "Minecraft"], "VooV Meeting": ["VooV"],
            "Microsoft Teams": ["Teams"], "Übersicht": ["Ubersicht", "Uebersicht"], "Microsoft OneNote": ["OneNote"]}
_COMMON_ALIASES = {"word", "teams", "settings", "prism", "zoom"}


def _aliases(app: str) -> list[str]:
    out = [app] + _ALIASES.get(app, [])
    if app.startswith("Microsoft "):
        out.append(app[len("Microsoft "):])
    return out


def _match(text: str, a: str) -> int | None:
    if len(a) < 3 and a != "TV":
        return None
    rx = re.escape(a).replace(r"\ ", r"\s+")
    if a.casefold() in _COMMON or a.casefold() in _COMMON_ALIASES:
        # "in the photos folder" is about files, not the Photos app
        if a == "TV":           # "what's on TV tonight" is a question for the web
            return m.start() if (m := re.search(r"\btv\s+app\b", text, re.I)) else None
        on = r"\bon\s+steam\b|" if a == "Steam" else ""         # not for the others: "on maps", "on notes" can be anything
        pat = on + rf"\b{_VERB}{rx}\b(?!\.\w)(?!\s+(sub)?(folder|director(y|ies)|dir|files?)\b)|\b{rx}\s+(app|meeting|call)\b"
    else:
        pat = rf"(?<![\w./]){rx}(?![\w/])"   # not inside a path (…/Caches/arduino)
    m = re.search(pat, text, re.I)
    return m.start() if m else None

