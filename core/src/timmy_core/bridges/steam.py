"""Steam: its appmanifest files say what's installed, steam:// links do the rest. Account files are never read."""
import datetime as dt
import re
import urllib.parse
from pathlib import Path

from ._shared import open_link, pick
from .lib import Bridge

ROOT = Path("~/Library/Application Support/Steam/steamapps").expanduser()
NOT_GAMES = {"228980"}          # Steamworks Common Redistributables

bridge = Bridge("Steam", "com.valvesoftware.steam", keep_open=True, about="""
installed_games lists the Steam games on this Mac. start_game starts one of them. store_page shows a game in Steam's store;
only the user buys. Games from itch or Minecraft are in other apps.""")


def _field(text: str, key: str) -> str:
    m = re.search(rf'"{key}"\s+"((?:[^"\\]|\\.)*)"', text)
    return re.sub(r"\\(.)", r"\1", m.group(1)) if m else ""


def _games() -> list[dict]:
    folders, listed = [ROOT], ROOT / "libraryfolders.vdf"
    if listed.is_file():
        folders += [Path(re.sub(r"\\(.)", r"\1", p)) / "steamapps" for p in re.findall(r'"path"\s+"([^"]+)"', listed.read_text("utf-8", "replace"))]
    out = {}
    for f in folders:
        for m in f.glob("appmanifest_*.acf") if f.is_dir() else ():
            t = m.read_text("utf-8", "replace")
            i = _field(t, "appid")
            if i.isdigit() and i not in NOT_GAMES:
                out[i] = {"id": i, "name": _field(t, "name") or i, "ready": int(_field(t, "StateFlags") or 0) & 4,
                          "size": int(_field(t, "SizeOnDisk") or 0), "played": int(_field(t, "LastPlayed") or 0)}
    return sorted(out.values(), key=lambda g: g["name"].casefold())


def _pick(game: str) -> dict:
    return pick(game, [(g["id"], g["name"], g) for g in _games()], "installed Steam game")


@bridge.tool(0)
def installed_games() -> str:
    """The Steam games on this Mac: name, size, when last played."""
    return "\n".join(f"- {g['name']} [{g['id']}], {g['size'] / 1e9:.1f} GB, "
                     + (f"last played {dt.date.fromtimestamp(g['played'])}" if g["played"] else "never played")
                     + ("" if g["ready"] else ", not fully installed") for g in _games()) or "No Steam games are installed on this Mac."


@bridge.tool(1)
def start_game(game: str) -> str:
    """Start an installed Steam game, by name or id."""
    g = _pick(game)
    if not g["ready"]:
        return f"{g['name']} isn't fully installed yet."
    open_link(f"steam://rungameid/{g['id']}", bridge.path)
    return f"Asked Steam to start {g['name']}."


@bridge.tool(1)
def store_page(game: str) -> str:
    """Show a game's page in Steam's store, or search the store if it isn't installed. Buys nothing."""
    hit = [g for g in _games() if game.strip().casefold() in (g["id"], g["name"].casefold())]
    if hit:
        open_link(f"steam://store/{hit[0]['id']}", bridge.path)
        return f"Opened the store page of {hit[0]['name']}."
    if not game.strip():
        return "Say which game."
    open_link("steam://openurl/https://store.steampowered.com/search/?term=" + urllib.parse.quote(game.strip(), safe=""), bridge.path)
    return f"Opened Steam's store with a search for {game.strip()}."


SAMPLES = {"installed_games": {}, "start_game": {"game": "Portal"}, "store_page": {"game": "Half-Life & more"}}
