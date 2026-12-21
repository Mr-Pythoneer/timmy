"""Apps Timmy may open but never read or operate: password managers, the firewall, and exam/test apps.

Enforced in code at two points: the policy (scripts or UI reads that name one of these apps are blocked) and
`tools.ui.bridge_call` (screenshots, accessibility reads, presses and keyboard/mouse input are refused while
one of them is the target or in front). Opening, activating and quitting stay allowed.
"""
from __future__ import annotations

import re

SENSITIVE_APPS: dict[str, str] = {
    # name (lowercase) -> why
    "bitwarden": "it's a password manager",
    "1password": "it's a password manager",
    "1password 7": "it's a password manager",
    "passwords": "it holds your passwords",
    "keychain access": "it holds your passwords and keys",
    "little snitch": "it's your firewall",
    "exam.net": "it's an exam app",
    "nwea secure testing browser": "it's a test app",
}
SENSITIVE_BUNDLES = {"com.bitwarden.desktop", "com.1password.1password", "com.agilebits.onepassword7",
                     "com.apple.Passwords", "com.apple.keychainaccess", "at.obdev.littlesnitch",
                     "net.exam.examnet", "com.nwea.securetestingbrowser"}


def why_sensitive(app: str | None) -> str | None:
    if not app:
        return None
    a = " ".join(str(app).casefold().removesuffix(".app").split())
    if a in SENSITIVE_APPS:
        return SENSITIVE_APPS[a]
    if str(app) in SENSITIVE_BUNDLES or a in {b.casefold() for b in SENSITIVE_BUNDLES}:
        return "it's a protected app"
    return None


_ONLY_LIFECYCLE = re.compile(r"^\s*(activate|launch|quit|run|reopen)\s*$", re.I)


def osa_touches_sensitive(script: str, apps: set[str]) -> str | None:
    """A script that does more than activate/launch/quit one of these apps. Returns the app name or None."""
    procs = {" ".join(m.group(1).casefold().split()) for m in
             re.finditer(r'\b(?:process|application process)\s+"([^"]+)"', script, re.I)}
    for p in procs:
        if why_sensitive(p):
            return p                     # System Events reading/driving its windows: never
    for a in apps:
        if why_sensitive(a):
            # only `tell application "X" to activate|quit|launch` (one-liners) are allowed
            pat = re.compile(r'tell\s+application\s+"' + re.escape(a) + r'(\.app)?"\s+to\s+(\w+)\s*$', re.I | re.M)
            lines = [ln for ln in script.strip().splitlines() if ln.strip()]
            if len(lines) == 1 and (m := pat.search(lines[0])) and _ONLY_LIFECYCLE.match(m.group(2)):
                continue
            return a
    return None
