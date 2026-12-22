"""Append-only, hash-chained audit log with secret redaction.

One JSON object per line in ``~/.timmy/audit/YYYY-MM-DD.jsonl`` (dir 0700, file 0600).
Every record carries ``prev`` (sha256 of the previous line's bytes, ``"0"*64`` for
the first line of a file) and ``hash`` (sha256 of the record serialised without
``hash``). A small ``<file>.head`` sidecar remembers the last seq/hash, so
``verify()`` also notices when the newest lines are cut off.

Secrets are redacted before anything touches the disk.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import enum
import fcntl
import hashlib
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any

ZERO = "0" * 64
MAX_STR = 2000
KINDS = {"request", "plan", "proposal", "decision", "confirm", "result", "final", "error", "injection_flag"}

# ---------------------------------------------------------------- redaction

_KEY_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),                        # OpenAI / Anthropic (sk-ant-…)
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),                    # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),                  # Slack
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                    # AWS access key ids
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),                       # Google API keys
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),                      # GitLab
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),    # Stripe
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),  # JWT
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),                            # Hugging Face
]
# generic: a long hex/base64 blob right after key|token|secret|password
_GENERIC = re.compile(
    r"((?:api[_-]?key|access[_-]?key|secret|token|password|passwd|auth|key)[\"']?\s*[:=]?\s*[\"']?\s*)"
    r"([A-Fa-f0-9]{32,}|[A-Za-z0-9+/=_\-]{32,})", re.I)
_PASSWORD = re.compile(r"(\b(?:password|passwd|pwd|pass|passphrase)\s*[=:]\s*[\"']?)([^\s\"'&;,]+)", re.I)
_PASSWORD_FLAG = re.compile(r"(--password[= ]\s*[\"']?)([^\s\"']+)", re.I)
_BEARER = re.compile(r"(\b(?:Bearer|Basic|token)\s+)([A-Za-z0-9._~+/=\-]{16,})")
_URL_CRED = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^@\s/]+)(@)", re.I)
_DASH_P = re.compile(r"((?:^|\s)-p)(?=\S)(?!\d+(?:\s|$))(\S{4,})")
_CARD_RUN = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_SECRET_KEYS = re.compile(r"(password|passwd|secret|token|api[_-]?key|apikey|private[_-]?key|credential|cookie)", re.I)

R = "[REDACTED]"


def luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


_IIN = re.compile(r"^(4|5[1-5]|2(2[2-9]|[3-6]\d|7[01]|720)|3[47]|3(0[0-5]|[68])|35(2[89]|[3-8]\d)|6011|65|64[4-9]|62)")


def _cardlike(digits: str) -> bool:
    """Luhn-valid, not all one digit, and starts like a real card (Visa, MC, Amex, Discover, JCB, Diners,
    UnionPay). Without the prefix test, timestamps like 20261220224301 were redacted as cards."""
    return luhn_valid(digits) and len(set(digits)) > 1 and bool(_IIN.match(digits))


def find_card_numbers(text: str) -> list[str]:
    """Card-like 13–19 digit runs (spaces/dashes allowed) that pass the Luhn check."""
    out = []
    for m in _CARD_RUN.finditer(text):
        digits = re.sub(r"[ -]", "", m.group(0))
        if _cardlike(digits):
            out.append(m.group(0))
    return out


def redact(text: str) -> str:
    """Remove secrets from one string. Idempotent."""
    s = text
    for pat in _KEY_PATTERNS:
        s = pat.sub(R, s)
    s = _URL_CRED.sub(lambda m: m.group(1) + R + m.group(3), s)
    s = _BEARER.sub(lambda m: m.group(1) + R, s)
    s = _GENERIC.sub(lambda m: m.group(1) + R, s)
    s = _PASSWORD.sub(lambda m: m.group(1) + R if m.group(2) != R else m.group(0), s)
    s = _PASSWORD_FLAG.sub(lambda m: m.group(1) + R if m.group(2) != R else m.group(0), s)
    s = _DASH_P.sub(lambda m: m.group(1) + R, s)

    def card(m: re.Match) -> str:
        digits = re.sub(r"[ -]", "", m.group(0))
        return "[REDACTED-CARD]" if _cardlike(digits) else m.group(0)

    s = _CARD_RUN.sub(card, s)
    return s


def _cap(s: str) -> str:
    if len(s) <= MAX_STR:
        return s
    return s[:MAX_STR] + f"…[{len(s) - MAX_STR} chars cut]"


def _clean(v: Any, key: str | None = None, depth: int = 0) -> Any:
    """Make a value JSON-safe, redacted and capped."""
    if depth > 20:
        return "[too deep]"
    if isinstance(v, enum.Enum):
        v = v.value
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        v = {f.name: getattr(v, f.name) for f in dataclasses.fields(v)}
    if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("utf-8", "replace")
    if isinstance(v, os.PathLike):
        v = os.fspath(v)
    if isinstance(v, str):
        if key and _SECRET_KEYS.search(key) and v:
            return R
        return _cap(redact(v))
    if isinstance(v, dict):
        return {(_cap(redact(str(k)))): _clean(x, str(k), depth + 1) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_clean(x, key, depth + 1) for x in v]
    return _cap(redact(repr(v)))


def _canon(rec: dict) -> bytes:
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------- the log

class AuditLog:
    """Append-only JSONL audit log.

    ``path`` may be a file (written as-is) or a directory (daily files inside it).
    The default is ``~/.timmy/audit/`` with one file per local day.
    """

    def __init__(self, path: Path | None = None):
        p = Path(path).expanduser() if path is not None else Path.home() / ".timmy" / "audit"
        if p.suffix in (".jsonl", ".json", ".log") and not p.is_dir():
            self._dir, self._fixed = p.parent, p
        else:
            self._dir, self._fixed = p, None
        self.session = uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        self._ensure_dir()

    # --- files

    def _ensure_dir(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)

    @property
    def path(self) -> Path:
        """The file the next record goes to."""
        if self._fixed is not None:
            return self._fixed
        return self._dir / f"{_dt.date.today().isoformat()}.jsonl"

    def tail(self, n: int = 200, kinds: set[str] | None = None, max_days: int = 7) -> list[dict]:
        """The newest ``n`` records (newest last), across daily files, optionally only some kinds. Read-only:
        the panel's Log tab (Phase 7). Records are already redacted when written."""
        files = [self._fixed] if self._fixed is not None else sorted(self._dir.glob("*.jsonl"), reverse=True)[:max_days]
        out: list[dict] = []
        for f in files:
            try:
                lines = f.read_text(errors="replace").split("\n")   # not splitlines: text may hold U+2028
            except OSError:
                continue
            got = []
            for line in lines:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or (kinds and rec.get("kind") not in kinds):
                    continue
                rec.pop("hash", None)
                rec.pop("prev", None)
                got.append(rec)
            out = got + out
            if len(out) >= n:
                break
        return out[-n:]

    @staticmethod
    def _head_path(p: Path) -> Path:
        return p.with_name(p.name + ".head")

    @staticmethod
    def _last_line(fd: int) -> bytes | None:
        size = os.lseek(fd, 0, os.SEEK_END)
        if size == 0:
            return None
        chunk, pos, buf = 4096, size, b""
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            os.lseek(fd, pos, os.SEEK_SET)
            buf = os.read(fd, step) + buf
            stripped = buf.rstrip(b"\n")
            nl = stripped.rfind(b"\n")
            if nl >= 0:
                return stripped[nl + 1:]
        return buf.rstrip(b"\n") or None

    # --- writing

    def write(self, **fields) -> dict:
        """Append one record. Returns the record as stored (redacted, with seq/prev/hash)."""
        with self._lock:
            self._ensure_dir()
            p = self.path
            fd = os.open(p, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                last = self._last_line(fd)
                if last is None:
                    prev, seq = ZERO, 1
                else:
                    prev = _sha(last)
                    try:
                        seq = int(json.loads(last).get("seq", 0)) + 1
                    except (ValueError, AttributeError):
                        seq = 1
                rec: dict[str, Any] = {
                    "ts": _dt.datetime.now().astimezone().isoformat(timespec="milliseconds"),
                    "session": str(fields.pop("session", None) or self.session),
                    "seq": seq,
                    "kind": str(fields.pop("kind", "error")),
                }
                for k in ("tool", "args", "tier", "decision", "rule", "summary"):
                    if k in fields:
                        rec[k] = fields.pop(k)
                rec.update(fields)
                for k in ("prev", "hash"):
                    rec.pop(k, None)
                rec = {k: (_clean(v, k) if k not in ("ts", "seq") else v) for k, v in rec.items()}
                rec["prev"] = prev
                rec["hash"] = _sha(_canon(rec))
                line = _canon(rec) + b"\n"
                os.write(fd, line)
                os.fsync(fd)
                self._write_head(p, seq, rec["hash"])
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            return rec

    def _write_head(self, p: Path, seq: int, h: str) -> None:
        hp = self._head_path(p)
        tmp = hp.with_name(hp.name + f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, f"{seq} {h}\n".encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, hp)

    # --- verifying

    def verify(self, path: Path | None = None) -> tuple[bool, str]:
        """Recompute the hash chain. Returns (ok, message)."""
        p = Path(path) if path is not None else self.path
        if not p.exists():
            return True, f"{p.name}: no log yet"
        data = p.read_bytes()
        if data and not data.endswith(b"\n"):
            return False, f"{p.name}: the last line is incomplete (truncated or edited)"
        lines = data.split(b"\n")[:-1] if data else []
        prev, last_hash, last_seq = ZERO, None, 0
        for n, line in enumerate(lines, 1):
            try:
                rec = json.loads(line)
            except ValueError:
                return False, f"{p.name} line {n}: not valid JSON (edited)"
            if not isinstance(rec, dict) or "hash" not in rec:
                return False, f"{p.name} line {n}: missing hash (edited)"
            if rec.get("prev") != prev:
                return False, f"{p.name} line {n}: chain broken (a line before it was deleted, edited or reordered)"
            h = rec.pop("hash")
            if _sha(_canon(rec)) != h:
                return False, f"{p.name} line {n}: hash mismatch (this line was edited)"
            if rec.get("seq") != last_seq + 1:
                return False, f"{p.name} line {n}: seq {rec.get('seq')} after {last_seq} (lines deleted)"
            last_seq = rec["seq"]
            prev, last_hash = _sha(line), h
        hp = self._head_path(p)
        if hp.exists():
            try:
                hseq, hhash = hp.read_text().split()
                hseq_i = int(hseq)
            except ValueError:
                return False, f"{p.name}: head file is damaged"
            if hseq_i != last_seq or hhash != last_hash:
                return False, (f"{p.name}: the log ends at seq {last_seq} but {hseq_i} records were written "
                               "(newest lines deleted or replaced)")
        elif lines:
            return False, f"{p.name}: head file is missing"
        return True, f"{p.name}: ok, {len(lines)} records"


__all__ = ["AuditLog", "redact", "find_card_numbers", "luhn_valid", "KINDS"]
