"""Anki: decks and cards from its collection (read-only). New cards go through the AnkiConnect add-on, if it's there."""
import datetime as dt
import html
import json
import time
from pathlib import Path

from ._shared import LIKE_WORDS, around, has_words, like_words, pick, plain
from .lib import Bridge, BridgeError, http_json, limit, sqlite_rows

ROOT = Path("~/Library/Application Support/Anki2").expanduser()
CONNECT = "http://127.0.0.1:8765/"
DECK = "case when c.odid then c.odid else c.did end"       # a card in a filtered deck still belongs to its own

bridge = Bridge("Anki", "net.ankiweb.launcher", about="""
decks says how many cards are due. search_cards finds cards by their words. add_card makes a new one; it needs the free
AnkiConnect add-on and Anki open.""")


def _rows(sql: str, params: tuple = ()) -> list[tuple]:
    found = sorted(ROOT.glob("*/collection.anki2"), key=lambda p: p.stat().st_mtime)
    if not found:
        raise BridgeError("Anki has no collection yet.")
    try:
        return sqlite_rows(found[-1], sql, params)
    except BridgeError as e:
        if "locked" in str(e):
            raise BridgeError("Anki is open, and while it's open nobody else can read its cards. Ask the user to close Anki, then try again.") from None
        raise


def _decks() -> dict[int, str]:
    # "not indexed": the index on names uses a sort order only Anki has
    return {i: n.replace("\x1f", "::") for i, n in _rows("select id, name from decks not indexed")}


def _today() -> int:
    """Anki's day number: days since the collection was made, and the day starts at the rollover hour."""
    conf = {k: json.loads(v) for k, v in _rows("select KEY, val from config where KEY in ('rollover', 'creationOffset')")}
    crt, now = _rows("select crt from col")[0][0], dt.datetime.now()
    west = conf.get("creationOffset")
    made = (dt.datetime.fromtimestamp(crt) if west is None else dt.datetime.fromtimestamp(crt, dt.timezone(dt.timedelta(minutes=-west)))).date()
    return max(0, (now.date() - made).days - (now.hour < conf.get("rollover", 4)))


@bridge.tool(0)
def decks() -> str:
    """The Anki decks, with how many cards are due now, in learning and new."""
    names, today = _decks(), _today()
    rows = _rows(f"""select {DECK}, count(*), sum(c.queue = 2 and c.due <= ?), sum((c.queue = 1 and c.due <= ?) or (c.queue = 3 and c.due <= ?)),
        sum(c.queue = 0) from cards c group by 1""", (today, int(time.time()) + 1200, today))
    return "\n".join(f"- {names.get(d, '?')}: {due} to review, {learn} in learning, {new} new, {n} cards in all"
                     for d, n, due, learn, new in sorted(rows, key=lambda r: names.get(r[0], "?"))) + \
        "\n(Before the deck's daily limits, so Anki may show fewer.)" if rows else "There are no cards yet."


@bridge.tool(0)
def search_cards(text: str, deck: str = "", count: int = 10) -> str:
    """Anki cards that have these words. deck is optional."""
    names = _decks()
    only = pick(deck, [(str(i), n, n) for i, n in names.items()], "deck") if deck.strip() else ""
    rows = _rows(f"""select n.flds, min({DECK}) from notes n join cards c on c.nid = n.id
        where not exists (select 1 from {LIKE_WORDS} w where n.flds not like w.value escape '\\') group by n.id order by n.id desc""", (like_words(text),))
    out = []
    for flds, d in rows:
        parts, name = [plain(f) for f in flds.split("\x1f")], names.get(d, "?")
        if has_words(text, " ".join(parts)) and (not only or name == only or name.startswith(only + "::")):
            shown = [" ".join(p.split())[:200] for p in parts if p][:3]
            if not any(has_words(text, s) for s in shown):
                shown.append(around(text, " ".join(parts)))
            out.append(f"- {' | '.join(shown)} ({name})")
    n = limit(count, 30)
    return "\n".join(out[:n]) + (f"\n({len(out)} found, {n} shown.)" if len(out) > n else "") or "No card has that."


def _connect(action: str, **params) -> object:
    r = http_json(CONNECT, {"action": action, "version": 6, "params": params}, app="AnkiConnect")
    if not isinstance(r, dict) or "error" not in r or r["error"]:
        raise BridgeError(f"Anki said no: {r.get('error') if isinstance(r, dict) else r}")
    return r["result"]


@bridge.tool(2)
def add_card(deck: str, front: str, back: str) -> str:
    """Add a card with a front and a back to a deck that exists."""
    try:                                     # Scanner uses the same port, so first a plain GET: who is there?
        there = "AnkiConnect v." in str(http_json(CONNECT, timeout=4))
    except BridgeError:
        there = False
    if not there:
        return ("Not added: that needs Anki to be open with the free AnkiConnect add-on. The user can get it in Anki: Tools → Add-ons → "
                "Get Add-ons → code 2055492159, then restart Anki. (It uses port 8765, like the user's Scanner; only one of them can have it.)")
    if not front.strip() or not back.strip():
        return "Both front and back need some text."
    name = pick(deck, [(n, n, n) for n in _connect("deckNames")], "deck")
    fields = {k: html.escape(v.strip(), quote=False).replace("\n", "<br>") for k, v in (("Front", front), ("Back", back))}
    _connect("addNote", note={"deckName": name, "modelName": "Basic", "fields": fields, "options": {"allowDuplicate": False}, "tags": ["timmy"]})
    return f"Added the card to {name}."


SAMPLES = {"decks": {}, "search_cards": {"text": "the", "count": 3}, "add_card": {"deck": "Default", "front": "a < b", "back": "yes"}}
