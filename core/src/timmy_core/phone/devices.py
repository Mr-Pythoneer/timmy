"""Which phones may talk to Timmy.

A phone gets in with a code shown on the Mac. The code works once, for five minutes, and dies after five wrong guesses.
In return the phone gets a long random token. Only fingerprints (SHA-256) of the code and the tokens are written down, so
somebody who reads these files still can't get in. They live in ~/.timmy/state, where Timmy itself may not write.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"       # no 0/O, 1/I/L: people type this
CODE_LENGTH, CODE_LASTS_S, GUESSES = 8, 300, 5
MAX_DEVICES = 10


def fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def tidy(code: str) -> str:
    return "".join(c for c in str(code).upper() if c in LETTERS)


class Devices:
    def __init__(self, folder: str | os.PathLike[str]):
        self.folder = Path(folder).expanduser()

    def new_code(self) -> str:
        """A fresh code. Any older one stops working."""
        code = "".join(secrets.choice(LETTERS) for _ in range(CODE_LENGTH))
        with self._locked():
            self._write("code.json", {"code": fingerprint(code), "until": time.time() + CODE_LASTS_S, "guesses": GUESSES})
        return f"{code[:4]}-{code[4:]}"

    def redeem(self, code: str, name: str) -> str | None:
        """The new phone's token, or None if the code is wrong, used or too old."""
        with self._locked():
            waiting = self._read("code.json", {})
            if not waiting or waiting["until"] < time.time() or waiting["guesses"] <= 0:
                self._forget("code.json")
                return None
            if not hmac.compare_digest(fingerprint(tidy(code)), waiting["code"]):
                waiting["guesses"] -= 1
                self._write("code.json", waiting)
                return None
            devices = self._read("devices.json", [])
            if len(devices) >= MAX_DEVICES:
                return None
            self._forget("code.json")
            token = secrets.token_urlsafe(32)
            name = "".join(c for c in " ".join(str(name).split()) if c.isprintable())[:40] or "Phone"
            devices.append({"id": secrets.token_hex(4), "name": name, "token": fingerprint(token), "since": int(time.time())})
            self._write("devices.json", devices)
            return token

    def find(self, token: str | None) -> dict | None:
        """The phone this token belongs to. Read from disk each time, so a removed phone is out at once."""
        if not token:
            return None
        mine, found = fingerprint(token), None
        for d in self._read("devices.json", []):
            if hmac.compare_digest(mine, d["token"]):
                found = d
        return found

    def all(self) -> list[dict]:
        return [{k: d[k] for k in ("id", "name", "since")} for d in self._read("devices.json", [])]

    def remove(self, device_id: str) -> bool:
        with self._locked():
            devices = self._read("devices.json", [])
            left = [d for d in devices if d["id"] != device_id]
            self._write("devices.json", left)
            return len(left) < len(devices)

    # ---- files

    @contextlib.contextmanager
    def _locked(self):
        """The app's `phone pair` and the server are separate programs, so they take turns."""
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        fd = os.open(self.folder / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self, name: str, default):
        try:
            data = json.loads((self.folder / name).read_text())
        except (OSError, ValueError):
            return default                   # a broken file lets nobody in
        return data if isinstance(data, type(default)) else default

    def _write(self, name: str, data) -> None:
        new = self.folder / f".{name}.new"
        fd = os.open(new, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(new, self.folder / name)

    def _forget(self, name: str) -> None:
        (self.folder / name).unlink(missing_ok=True)
