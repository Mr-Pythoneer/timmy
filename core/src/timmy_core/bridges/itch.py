"""itch: what's installed, from its own butler.db, and its documented itch:// links. Logins and keys are never read."""
from pathlib import Path

from ._shared import open_link, pick
from .lib import Bridge, sqlite_rows

DB = Path("~/Library/Application Support/itch/db/butler.db").expanduser()

bridge = Bridge("itch", "io.itch.mac", keep_open=True, about="""
installed_games lists what itch.io installed on this Mac. game_page shows one in the app. start_game starts one after the
user says yes in itch's own window.""")


def _games() -> list[tuple]:
    return sqlite_rows(DB, """select g.id, g.title, coalesce(g.short_text, ''), coalesce(g.classification, 'game'), max(coalesce(c.installed_size, 0)),
        sum(coalesce(c.seconds_run, 0)) from caves c join games g on g.id = c.game_id group by g.id order by g.title collate nocase""")


def _pick(game: str) -> tuple:
    return pick(game, [(str(g[0]), g[1] or str(g[0]), g) for g in _games()], "installed itch game")


@bridge.tool(0)
def installed_games() -> str:
    """The games and tools itch installed, with what they are and the time played."""
    return "\n".join(f"- {t} [{i}]" + (f" ({kind})" if kind != "game" else "") + (f": {text[:120]}" if text else "")
                     + f", {size / 1e6:.0f} MB, " + (f"{sec / 60:.0f} min played" if sec else "never played")
                     for i, t, text, kind, size, sec in _games()) or "Nothing from itch is installed."


@bridge.tool(1)
def game_page(game: str) -> str:
    """Show an installed game's page in itch."""
    g = _pick(game)
    open_link(f"itch://games/{int(g[0])}", bridge.path)
    return f"Opened {g[1]} in itch."


@bridge.tool(1)
def start_game(game: str) -> str:
    """Start an installed itch game. itch asks the user to confirm first."""
    g = _pick(game)
    open_link(f"itch://install?game_id={int(g[0])}&launch", bridge.path)
    return f"itch is asking whether to start {g[1]}. The user has to confirm there."


SAMPLES = {"installed_games": {}, "game_page": {"game": "Celeste Classic"}, "start_game": {"game": "Celeste Classic"}}
