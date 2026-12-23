"""ClassCapture, the user's own class recorder: its recordings, from the files it keeps. Starting or stopping a recording is
left out on purpose: that records people."""
import json
from pathlib import Path

from ._shared import around, has_words, iso, open_link, pick, when
from .lib import Bridge, BridgeError, limit

ROOT = Path("~/ClassCapture/sessions").expanduser()

bridge = Bridge("ClassCapture", "io.github.mrpythoneer.classcapture", keep_open=True, about="""
Recordings of the user's classes. recordings lists them, recording_summary tells what one was about, search_recordings looks
through what was said, open_recording plays one. Timmy can't start or stop a recording; the user does that.""")


def _json(p: Path) -> object:
    try:
        return json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _all() -> list[dict]:
    """Newest first."""
    out = []
    for f in ROOT.glob("*/session.json"):
        s, filed, summary = _json(f), _json(f.parent / "filing.json") or {}, _json(f.parent / "summary.json") or {}
        try:
            out.append({"id": f.parent.name, "dir": f.parent, "at": iso(s["startedAt"]), "min": float(s["audioSec"]) / 60, "state": s["state"],
                        "title": filed.get("title") or summary.get("title") or s["title"] or "(no title)", "summary": summary})
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out, key=lambda r: r["at"], reverse=True)


def _pick(recording: str) -> dict:
    rows = _all()
    if recording.strip().casefold() in ("last", "latest", "newest") and rows:
        return rows[0]
    return pick(recording, [(r["id"], f"{r['title']}, {when(r['at'])}", r) for r in rows], "recording")


def _line(r: dict) -> str:
    return f"- {when(r['at'])}: {r['title']}, {r['min']:.0f} min [{r['id']}]" + ("" if r["state"] == "filed" else f" ({r['state']})")


@bridge.tool(0)
def recordings(text: str = "", count: int = 15) -> str:
    """Class recordings, newest first: date, title, length. text is optional and looks in the titles."""
    rows = [r for r in _all() if has_words(text, r["title"])]
    n = limit(count)
    return "\n".join(_line(r) for r in rows[:n]) + (f"\n({len(rows)} in all.)" if len(rows) > n else "") or "No recordings like that."


@bridge.tool(0)
def recording_summary(recording: str = "last") -> str:
    """What a recorded class was about, its key terms and homework. recording: last, a title, or the id in [ ]."""
    r = _pick(recording)
    s, out = r["summary"], [_line(r)]
    for part in s.get("overview") or []:
        out += [str(part.get("heading") or ""), *(f"- {b}" for b in part.get("bullets") or [])]
    for name, key in (("Key terms", "keyTerms"), ("Homework", "homework")):
        if s.get(key):
            out.append(f"{name}: " + "; ".join(x if isinstance(x, str) else " ".join(str(v) for v in x.values() if v) if isinstance(x, dict) else str(x) for x in s[key]))
    return "\n".join(out) if s else out[0] + "\nIt has no summary."


@bridge.tool(0)
def search_recordings(text: str, count: int = 8) -> str:
    """Where in the class recordings something was said: the class, the minute and the words."""
    if not text.strip():
        return "Say what to look for."
    out, n = [], limit(count, 20)
    for r in _all():
        parts = _json(r["dir"] / "paragraphs.json")
        for p in parts if isinstance(parts, list) else []:
            if len(out) < n and has_words(text, str(p.get("text"))):
                out.append(f"{_line(r)}\n  at {int(p.get('startSec') or 0) // 60}:{int(p.get('startSec') or 0) % 60:02}: {around(text, p['text'], 220)}")
    return "\n".join(out) or "That wasn't said in any recording."


@bridge.tool(1)
def open_recording(recording: str = "last") -> str:
    """Open a recording's video or sound in the Mac's player. recording: last, a title, or the id in [ ]."""
    r = _pick(recording)
    for name in ("video.mp4", "audio.m4a"):
        if (r["dir"] / name).is_file():
            open_link(str(r["dir"] / name))
            return f"Opened the {'video' if name[0] == 'v' else 'sound'} of {r['title']}, {when(r['at'])}."
    raise BridgeError("That recording has no sound or video file here any more.")


SAMPLES = {"recordings": {"count": 3}, "recording_summary": {}, "search_recordings": {"text": "homework", "count": 2}, "open_recording": {}}
