"""Prism Launcher (Minecraft): the instances folder, and its documented --launch. accounts.json is never read."""
import datetime as dt
import json
import re
from pathlib import Path

from ._shared import pick
from .lib import Bridge, run

ROOT = Path("~/Library/Application Support/PrismLauncher").expanduser()
LOADERS = {"net.fabricmc.fabric-loader": "Fabric", "net.minecraftforge": "Forge", "net.neoforged": "NeoForge", "org.quiltmc.quilt-loader": "Quilt"}

bridge = Bridge("Prism Launcher", "org.prismlauncher.PrismLauncher", keep_open=True, about="""
Minecraft. instances lists the installations with their versions; mods and worlds look inside one; start_instance starts
Minecraft with one.""")


def _setting(file: Path, key: str) -> str:
    try:
        m = re.search(rf"^{key}=(.*)$", file.read_text("utf-8", "replace"), re.M)
    except OSError:
        return ""
    return m.group(1).strip().strip('"') if m else ""


def _instances() -> list[dict]:
    root = ROOT / Path(_setting(ROOT / "prismlauncher.cfg", "InstanceDir") or "instances").expanduser()     # may be absolute
    out = []
    for cfg in sorted(root.glob("*/instance.cfg")):
        d = cfg.parent
        try:
            parts = {c["uid"]: c.get("version") or c.get("cachedVersion") or "" for c in json.loads((d / "mmc-pack.json").read_text("utf-8"))["components"]}
        except (OSError, ValueError, KeyError, TypeError):
            parts = {}
        game = next((d / n for n in ("minecraft", ".minecraft") if (d / n).is_dir()), d / "minecraft")
        out.append({"id": d.name, "name": _setting(cfg, "name") or d.name, "version": parts.get("net.minecraft", "?"), "game": game,
                    "loader": next((f"{n} {parts[u]}" for u, n in LOADERS.items() if u in parts), "no mod loader"),
                    "last": int(_setting(cfg, "lastLaunchTime") or 0) / 1000, "hours": int(_setting(cfg, "totalTimePlayed") or 0) / 3600})
    return out


def _pick(name: str) -> dict:
    return pick(name, [(i["id"], i["name"], i) for i in _instances()], "Minecraft instance")


@bridge.tool(0)
def instances() -> str:
    """The Minecraft instances: name, version, mod loader, time played."""
    return "\n".join(f"- {i['name']}: Minecraft {i['version']}, {i['loader']}, {i['hours']:.1f} h played"
                     + (f", last on {dt.date.fromtimestamp(i['last'])}" if i["last"] else "") for i in _instances()) or "There are no instances yet."


@bridge.tool(0)
def mods(instance: str) -> str:
    """The mods in one Minecraft instance."""
    i = _pick(instance)
    names = sorted((f.name for f in (i["game"] / "mods").glob("*") if re.search(r"\.jar(\.disabled)?$", f.name)), key=str.casefold)
    return f"{len(names)} mods in {i['name']}:\n" + "\n".join(
        "- " + n.removesuffix(".disabled").removesuffix(".jar") + (" (off)" if n.endswith(".disabled") else "") for n in names) if names else f"{i['name']} has no mods."


@bridge.tool(0)
def worlds(instance: str) -> str:
    """The singleplayer worlds in one Minecraft instance, last played first."""
    i = _pick(instance)
    found = sorted(((f.stat().st_mtime, f.parent.name) for f in (i["game"] / "saves").glob("*/level.dat")), reverse=True)
    return "\n".join(f"- {n}, last played {dt.date.fromtimestamp(t)}" for t, n in found) or f"{i['name']} has no worlds."


@bridge.tool(1)
def start_instance(instance: str) -> str:
    """Start Minecraft with one instance."""
    i = _pick(instance)
    # -n: a second start only hands --launch to the Prism that's already running, and ends
    run(["/usr/bin/open", "-g", "-n", "-a", bridge.path, "--args", f"--launch={i['id']}"], timeout=20)
    return f"Asked Prism Launcher to start {i['name']}. Minecraft takes a minute."


SAMPLES = {"instances": {}, "mods": {"instance": "1.21"}, "worlds": {"instance": "1.21"}, "start_instance": {"instance": "1.21"}}
