"""Trilium Notes: titles and text from its database, read-only. Protected notes, options, tokens and code notes (one holds
another app's key) are never read. Changing notes would need an ETAPI token; opening one, its web access, which is off."""
from pathlib import Path

from ._shared import LIKE_WORDS, around, has_words, like_words, pick, plain
from .lib import Bridge, BridgeError, limit, sqlite_rows

DB = Path("~/Library/Application Support/trilium-data/document.db").expanduser()
# the user's own notes: not deleted, not protected, not Trilium's hidden system tree
MINE = """with recursive hidden(id) as (select '_hidden' union select b.noteId from branches b join hidden on b.parentNoteId = hidden.id where b.isDeleted = 0),
    mine as (select noteId, title, type, blobId, utcDateModified, dateModified from notes
             where isDeleted = 0 and isProtected = 0 and type in ('text', 'book') and noteId <> 'root' and noteId not in (select id from hidden)) """

bridge = Bridge("Trilium Notes", "com.electron.trilium-notes", keep_open=True, about="""
The user's notes. search_notes finds notes by words in the title or text, read_note reads one, recent_notes and notes_under
list them. Reading only: Timmy can't change notes here.""")


def _line(i: str, title: str, day: str) -> str:
    return f"- {title} [{i}], {day[:10]}"


def _pick(note: str) -> str:
    said = note.strip()
    if hit := sqlite_rows(DB, MINE + "select noteId from mine where noteId = ?", (said,)):
        return hit[0][0]
    rows = sqlite_rows(DB, MINE + f"""select noteId, title from mine where not exists
        (select 1 from {LIKE_WORDS} w where title not like w.value escape '\\') order by utcDateModified desc""", (like_words(said),))
    if not rows:
        raise BridgeError(f"No note has {said[:80]!r} in its title. Try search_notes.")
    return pick(said, [(i, t, i) for i, t in rows], "note")


@bridge.tool(0)
def recent_notes(count: int = 15) -> str:
    """The notes changed last."""
    return "\n".join(_line(*r) for r in sqlite_rows(DB, MINE + "select noteId, title, dateModified from mine order by utcDateModified desc limit ?",
                                                    (limit(count),))) or "There are no notes."


@bridge.tool(0)
def search_notes(text: str, count: int = 10) -> str:
    """Notes with these words in the title or text."""
    rows = sqlite_rows(DB, MINE + f"""select m.noteId, m.title, m.dateModified, coalesce(b.content, '') from mine m left join blobs b using (blobId)
        where not exists (select 1 from {LIKE_WORDS} w where m.title not like w.value escape '\\' and coalesce(b.content, '') not like w.value escape '\\')
        order by m.utcDateModified desc""", (like_words(text),))
    title, body = [], []
    for i, t, day, content in rows:
        if has_words(text, t):
            title.append(_line(i, t, day))
        elif has_words(text, t + " " + (words := plain(content))):
            body.append(f"{_line(i, t, day)}: {around(text, words)}")
    n, out = limit(count, 25), title + body
    return "\n".join(out[:n]) + (f"\n({len(out)} found, {n} shown.)" if len(out) > n else "") or "No note has that."


@bridge.tool(0)
def read_note(note: str) -> str:
    """Read one note, by title or by the id in [ ]."""
    i = _pick(note)
    title, content = sqlite_rows(DB, "select n.title, coalesce(b.content, '') from notes n left join blobs b using (blobId) where n.noteId = ?", (i,))[0]
    under = _children(i)
    return f"{title}\n\n{plain(content) or '(no text in it)'}" + (f"\n\nNotes under it: {len(under)} (notes_under lists them)" if under else "")


def _children(i: str) -> list[tuple]:
    return sqlite_rows(DB, MINE + """select m.noteId, m.title, m.dateModified from branches b join mine m using (noteId)
        where b.parentNoteId = ? and b.isDeleted = 0 order by b.notePosition""", (i,))


@bridge.tool(0)
def notes_under(note: str = "") -> str:
    """The notes inside a note, such as a class or folder. Without a note: the top level."""
    return "\n".join(_line(*r) for r in _children(_pick(note) if note.strip() else "root")) or "There are no notes under it."


SAMPLES = {"recent_notes": {"count": 5}, "search_notes": {"text": "the", "count": 3}, "read_note": {"note": "Classes"}, "notes_under": {}}
