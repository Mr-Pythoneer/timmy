"""Finds this Mac's name on your private network. It only looks: it never installs, signs in or changes anything."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

PLACES = ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def program() -> str | None:
    return shutil.which("tailscale") or next((p for p in PLACES if Path(p).exists()), None)


def _json(*args: str) -> dict:
    exe = program()
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, *args], capture_output=True, timeout=5, stdin=subprocess.DEVNULL)
        data = json.loads(out.stdout or b"{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return data if isinstance(data, dict) else {}


def status(port: int) -> dict:
    """{installed, name, shared, public}: shared = your devices can reach the page, public = so can the whole internet."""
    name = str((_json("status", "--json").get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    served = _json("serve", "status", "--json") if name else {}
    ours = [host for host, web in (served.get("Web") or {}).items()
            if any(str(h.get("Proxy", "")).rstrip("/").endswith(f":{port}") for h in (web.get("Handlers") or {}).values())]
    funnel = served.get("AllowFunnel") or {}
    return {"installed": program() is not None, "name": name, "shared": bool(ours), "public": any(funnel.get(h) for h in ours)}


class Hosts:
    """Is this one of the names a phone may use? Asks Tailscale about a name it doesn't know, at most once a minute."""

    def __init__(self, extra=()):
        self.known = {str(h).lower() for h in extra}
        self.looked = 0.0

    def __call__(self, name: str) -> bool:
        if name not in self.known and name.endswith(".ts.net") and (not self.looked or time.monotonic() - self.looked > 60):
            self.looked = time.monotonic()
            mine = str((_json("status", "--json").get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
            self.known |= {mine} - {""}
        return name in self.known
