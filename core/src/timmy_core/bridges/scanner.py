"""Scanner, the user's own breaking-news watcher: its dashboard on this Mac, GET only."""
import time
import urllib.parse

from ._shared import open_link, plain, when
from .lib import Bridge, BridgeError, http_json, limit

URL = "http://127.0.0.1:8765/"

bridge = Bridge("Scanner", "io.github.mrpythoneer.scanner.alerts", keep_open=True, about="""
The user's news watcher. latest_stories is what's new, search_stories looks for a subject, story gives one with its sources,
digest is the written summary (07:30 and 20:30). Say how well a story is confirmed.""")


def _get(path: str, **query) -> object:
    # AnkiConnect uses the same port: only what looks like Scanner's own status page counts
    try:
        there = http_json(URL + "api/status", timeout=5, app="Scanner")
    except BridgeError:
        there = None
    if not isinstance(there, dict) or not {"sources_total", "claude_cap"} <= there.keys():
        raise BridgeError("Scanner isn't running: its dashboard on this Mac (127.0.0.1:8765) doesn't answer. Tell the user; don't look for the news another way unless asked.")
    return http_json(URL + path + ("?" + urllib.parse.urlencode(query) if query else ""), timeout=20, app="Scanner")


def _stories(rows: object) -> str:
    out = []
    for e in rows if isinstance(rows, list) else []:
        out.append(f"- [{e['id']}] {e['headline']} ({e['status']}, {e['source_count']} source{'s' if e['source_count'] != 1 else ''}"
                   f"{', URGENT' if e['tier'] == 'urgent' else ''}, {when(e['last_seen'])})" + (f": {e['summary'][:240]}" if e["summary"] else ""))
    return "\n".join(out)


@bridge.tool(0)
def latest_stories(count: int = 10, urgent_only: bool = False) -> str:
    """The newest news stories, with how well each is confirmed."""
    return _stories(_get("api/events", tier="urgent" if urgent_only else "urgent,notable", muted=0, limit=limit(count, 25))) or "There are no stories."


@bridge.tool(0)
def search_stories(text: str, days: int = 7, count: int = 10) -> str:
    """News stories about a subject from the last days."""
    if not text.strip():
        return "Say what to look for."
    return _stories(_get("api/events", q=text.strip()[:100], since=int(time.time()) - limit(days, 365) * 86400, limit=limit(count, 25))) or "No story about that."


@bridge.tool(0)
def story(number: int) -> str:
    """One story with its sources and links. number is the one in [ ]."""
    try:
        e = _get(f"api/events/{int(number)}")
    except BridgeError as err:
        if "Not Found" in str(err):
            return f"There is no story {int(number)}."
        raise
    seen, lines = set(), []
    for i in e["items"]:
        if i["source_name"] not in seen and len(lines) < 12:
            seen.add(i["source_name"])
            lines.append(f"- {i['source_name']}, {when(i['published_at'])}: {' '.join(plain(i['title'] or i['text']).split())[:200]} {i['url']}")
    return f"{_stories([e])}\n{e['why']}\nSources:\n" + "\n".join(lines)


@bridge.tool(0)
def digest(which: str = "latest") -> str:
    """Scanner's written news summary. which: latest, morning or evening."""
    if which not in ("latest", "morning", "evening"):
        return "which is latest, morning or evening."
    found = _get("api/digests", limit=20)
    for d in found if isinstance(found, list) else []:
        if which in ("latest", d["slot"]):
            full = _get(f"api/digests/{int(d['id'])}")
            return f"{d['title'] or 'Digest'}, written {when(d['created_at'])}\n\n{full['body_md']}"
    return "There is no such digest yet."


@bridge.tool(1)
def open_dashboard() -> str:
    """Show Scanner's dashboard in the browser."""
    _get("api/status")
    open_link(URL)
    return "Opened Scanner's dashboard."


SAMPLES = {"latest_stories": {"count": 5}, "search_stories": {"text": "storm & flood"}, "story": {"number": 1}, "digest": {}, "open_dashboard": {}}
