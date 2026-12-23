"""macOS's own sandbox around every command Timmy runs: the backstop behind the policy.

The policy reads a command and decides; it can be fooled by a trick nobody thought of. So the command also runs
under `sandbox-exec` with a profile made from what the policy believed about it:

- "read"       (Tier 0) may write nothing but a private temp folder, no network, no app launches, no Apple events
- "contained"  (Tier 1) the same, plus the workspace
- "guard"      (Tier 2/3: allowed by you or by trust mode) anything, except the places that are never allowed:
               passwords, cookies, keys, Timmy's own code, settings, state and sockets

AppleScripts run outside it: apps refuse Apple events from a sandboxed program, so there the policy stands alone.

A command the policy called read-only that tries to write simply fails. `open` and `osascript` only get their
door opened when the policy saw them in the line and judged them.

`sandbox-exec` is marked deprecated by Apple but works on macOS 26 and is what Homebrew and SwiftPM use. Programs
that start their own sandbox can't run inside another one, so those are left out of "guard" (see _NESTED).
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
LEVELS = ("read", "contained", "guard")
# these call sandbox-exec themselves, which fails inside a sandbox
_NESTED = {"brew", "swift", "swiftc", "xcodebuild", "xcrun", "sandbox-exec", "bazel", "nix", "nix-shell", "nix-build"}
# set-uid programs can't start in a sandbox; these two only read
_SETUID_OK = ("/bin/ps", "/usr/bin/top")
_SETUID_ASKED = {"crontab": "/usr/bin/crontab", "at": "/usr/bin/at", "atq": "/usr/bin/atq", "atrm": "/usr/bin/atrm",
                 "traceroute": "/usr/sbin/traceroute", "traceroute6": "/usr/sbin/traceroute6"}   # named openly
# Apps refuse Apple events from a sandboxed program (error -10004, measured), so a named `osascript` runs outside.
# The policy has read its script by then; an unnamed one can't start at all below "guard".
_OSASCRIPT = "/usr/bin/osascript"
# Cookie stores and saved passwords by name, wherever they are (policy.sign_in_file has the same list). Only what is in
# them is off limits, so listing or searching a folder that has one still works. The price: a desktop app you start
# from a command can't keep its own cookies.
_SIGN_IN = (r"/(Default|Network|Profile [0-9]+|Guest Profile)/(Cookies|Web Data)(-journal|-wal|-shm)?$",
            r"/Library/Application Support/[^/]+/Cookies(-journal|-wal|-shm)?$",
            r"/(Login Data|Login Data For Account|cookies\.sqlite|key[34]\.db)(-journal|-wal|-shm)?$",
            r"/Cookies\.binarycookies$")
# system places the policy won't read for you, but ordinary programs need (the time zone lives in /var/db)
_NOT_ENFORCED = {Path("/private/var/db")}
_NEVER = ("/usr/bin/sudo", "/usr/bin/su", "/usr/bin/login", "/usr/bin/security")
# command-line tools that need their own saved sign-in to work at all; reading the file directly stays blocked
_OWN_LOGIN = {
    "gh": (".config/gh",), "git": (".ssh", ".config/gh", ".git-credentials", ".config/git/credentials", ".netrc"),
    "ssh": (".ssh",), "scp": (".ssh",), "sftp": (".ssh",), "rsync": (".ssh",), "mosh": (".ssh",), "ssh-add": (".ssh",),
    "aws": (".aws",), "gcloud": (".config/gcloud",), "az": (".azure",), "kubectl": (".kube",),
    "docker": (".docker/config.json",), "npm": (".npmrc",), "npx": (".npmrc",), "pnpm": (".npmrc",),
    "yarn": (".npmrc",), "gpg": (".gnupg",),
}


def available() -> bool:
    return sys.platform == "darwin" and os.access(SANDBOX_EXEC, os.X_OK)


def temp_dir() -> Path:
    """The only place a read-only command may write (here-documents and the like need one)."""
    d = Path(os.path.realpath(tempfile.gettempdir())) / "timmy-shell"
    d.mkdir(mode=0o700, exist_ok=True)
    return d


def _q(p: Any) -> str:
    return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _paths(ps: Iterable[Any]) -> str:
    out = []
    for p in ps:
        for v in dict.fromkeys((os.path.normpath(str(p)), os.path.realpath(str(p)))):   # the kernel sees real paths
            out.append(f"(subpath {_q(v)})")
    return " ".join(dict.fromkeys(out))


def profile(level: str, policy: Any, names: Iterable[str] = ()) -> str:
    assert level in LEVELS, level
    names = set(names)
    home = policy.home
    allowed_login = {home / r for n in names for r in _OWN_LOGIN.get(n, ())} if level == "guard" else set()
    secret = [p for p in policy.protected_paths if p not in allowed_login and p not in _NOT_ENFORCED]
    lines = ["(version 1)", "(allow default)"]
    if level != "guard":
        lines.append("(deny file-write*)")
        lines.append('(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") '
                     f'(literal "/dev/stdout") (literal "/dev/stderr") (regex #"^/dev/fd/") {_paths([temp_dir()])})')
        lines.append("(deny network*)")
        lines.append('(allow network-outbound (literal "/private/var/run/mDNSResponder") '
                     '(literal "/private/var/run/syslog"))')
        lines.append("(allow network* (local unix-socket))")
        if "osascript" not in names:
            lines += ["(deny appleevent-send)", '(deny process-exec (literal "/usr/bin/osascript"))']
        if not names & {"open", "osascript"}:
            lines += ["(deny lsopen)", '(deny process-exec (literal "/usr/bin/open"))']
        if "launchctl" not in names:
            lines.append('(deny process-exec (literal "/bin/launchctl"))')
        if "shortcuts" not in names:
            lines.append('(deny process-exec (literal "/usr/bin/shortcuts"))')
    outside = [*_SETUID_OK, *(v for k, v in _SETUID_ASKED.items() if level == "guard" and k in names)]
    if "osascript" in names:
        outside.append(_OSASCRIPT)
    # never, at any level
    lines.append(f"(deny file-write* {_paths(policy.self_paths)})")
    if level != "read":
        lines.append(f"(allow file-write* {_paths([policy.workspace])})")
    lines.append(f"(deny file-read* file-write* {_paths(secret)})")
    lines.append("(deny file-read-data file-write* " + " ".join(f'(regex #"{r}")' for r in _SIGN_IN) + ")")
    lines.append(f"(deny network-outbound {_paths([policy.run_dir])})")
    lines.append("(deny process-exec " + " ".join(f"(literal {_q(p)})" for p in _NEVER) + ")")
    lines.append("(allow process-exec (with no-sandbox) " + " ".join(f"(literal {_q(p)})" for p in outside) + ")")
    return "\n".join(lines) + "\n"


def wrap(argv: list[str], level: str, policy: Any, names: Iterable[str] = ()) -> tuple[list[str], dict[str, str]]:
    """(argv, extra env) that runs argv in the sandbox, or argv unchanged where there is none."""
    names = set(names)
    if not available() or not hasattr(policy, "protected_paths") or (level == "guard" and names & _NESTED):
        return argv, {}
    env = {}
    if level != "guard":
        t = str(temp_dir())
        env = {"TMPDIR": t + "/", "TMPPREFIX": t + "/zsh"}
    return [SANDBOX_EXEC, "-p", profile(level, policy, names), *argv], env


BLOCKED_HINT = ("[macOS stopped part of this command: Timmy rated it {what}, so it ran in a sandbox. If it really has to "
                "do more, use a command that says so openly, or ask the user.]")


def hint(output: str, level: str) -> str | None:
    """A note for the model when the sandbox probably caused the failure."""
    if "peration not permitted" not in output and "error -54" not in output:
        return None
    what = {"read": "read-only", "contained": "limited to the workspace"}.get(level, "off limits for some places")
    return BLOCKED_HINT.format(what=what)
