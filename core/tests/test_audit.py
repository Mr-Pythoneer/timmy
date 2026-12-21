"""Audit log: hash chain, redaction, verify(), permissions. Uses tmp_path only, never ~/.timmy/audit."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path

import pytest

from timmy_core.safety.audit import ZERO, AuditLog, find_card_numbers, luhn_valid, redact
from timmy_core.safety.policy import Action, Decision, Tier

FAKE_KEY = "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcdefXYZ"
CARD = "4111 1111 1111 1111"


@pytest.fixture
def log(tmp_path):
    return AuditLog(tmp_path / "audit")


def lines(p: Path) -> list[bytes]:
    return p.read_bytes().split(b"\n")[:-1]


def test_default_location_is_not_used_by_tests(log, tmp_path):
    assert str(log.path).startswith(str(tmp_path))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.jsonl", log.path.name)


def test_modes_dir_0700_file_0600(tmp_path):
    d = tmp_path / "deep" / "audit"
    lg = AuditLog(d)
    lg.write(kind="request", summary="hi")
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE(lg.path.stat().st_mode) == 0o600


def test_fixed_file_path(tmp_path):
    f = tmp_path / "a" / "log.jsonl"
    lg = AuditLog(f)
    lg.write(kind="request", summary="x")
    assert f.exists() and lg.path == f
    assert stat.S_IMODE(f.parent.stat().st_mode) == 0o700


def test_record_fields_and_chain(log):
    r1 = log.write(session="s1", kind="request", summary="open safari")
    r2 = log.write(session="s1", kind="decision", tool="run_shell", args={"command": "ls"}, tier=Tier.READ,
                   decision=Action.ALLOW, rule="shell.read_only")
    assert r1["seq"] == 1 and r2["seq"] == 2
    assert r1["prev"] == ZERO
    raw = lines(log.path)
    assert len(raw) == 2
    assert r2["prev"] == hashlib.sha256(raw[0]).hexdigest()
    for line, rec in zip(raw, (r1, r2)):
        stored = json.loads(line)
        assert stored == rec
        h = stored.pop("hash")
        assert h == hashlib.sha256(json.dumps(stored, sort_keys=True, separators=(",", ":"),
                                              ensure_ascii=False).encode()).hexdigest()
    for k in ("ts", "session", "seq", "kind", "tool", "args", "tier", "decision", "rule"):
        assert k in r2
    assert r2["tier"] == 0 and r2["decision"] == "allow"
    assert re.match(r"\d{4}-\d{2}-\d{2}T", r1["ts"])
    assert log.verify() == (True, f"{log.path.name}: ok, 2 records")


def test_dataclasses_paths_and_odd_types_serialise(log):
    d = Decision(Tier.DANGEROUS, Action.ASK, "perm delete", "shell.rm", True)
    rec = log.write(kind="decision", decision=d, extra={"p": Path("/tmp/x"), "s": {1}, "b": b"bytes"})
    assert rec["decision"]["rule"] == "shell.rm" and rec["decision"]["tier"] == 3
    assert rec["extra"]["p"] == "/tmp/x" and rec["extra"]["b"] == "bytes"
    assert log.verify()[0]


def test_session_default_and_override(log):
    a = log.write(kind="request")
    b = log.write(kind="request", session="custom")
    assert a["session"] == log.session and b["session"] == "custom"


def test_chain_continues_across_instances(tmp_path):
    d = tmp_path / "audit"
    AuditLog(d).write(kind="request", summary="one")
    r = AuditLog(d).write(kind="request", summary="two")
    assert r["seq"] == 2
    assert AuditLog(d).verify()[0]


# --------------------------------------------------------------- redaction never reaches disk

def test_secrets_never_reach_disk(log):
    log.write(kind="proposal", tool="run_shell",
              args={"command": f"export ANTHROPIC_API_KEY={FAKE_KEY}; curl -u me:password=hunter2 https://x"},
              summary=f"pay with {CARD} and password=hunter2",
              result=f"card 4111111111111111, key {FAKE_KEY}, gh ghp_abcdefghijklmnopqrstuvwxyz0123456789",
              nested=[{"text": f"mysql -uroot -phunter2 db; aws AKIAABCDEFGHIJKLMNOP"}])
    raw = log.path.read_text()
    for secret in ("sk-ant", FAKE_KEY, CARD, "4111111111111111", "hunter2", "ghp_abcdefghij", "AKIAABCDEFGHIJKLMNOP"):
        assert secret not in raw, secret
    assert "[REDACTED" in raw
    assert log.verify()[0]


def test_secret_named_fields_are_redacted(log):
    rec = log.write(kind="result", args={"password": "hunter2", "api_key": "abc", "user": "bob"})
    assert rec["args"] == {"password": "[REDACTED]", "api_key": "[REDACTED]", "user": "bob"}
    assert "hunter2" not in log.path.read_text()


@pytest.mark.parametrize("text,gone", [
    (f"token: {'a1' * 20}", "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"),
    ("secret=" + "Zm9vYmFyYmF6cXV4cXV1eGNvcmdlZ3JhdWx0Z2FycGx5", "Zm9vYmFyYmF6cXV4"),
    ("Authorization: Bearer abcdefghijklmnop0123456789", "abcdefghijklmnop0123"),
    ("xoxb-1234567890-abcdefghij", "xoxb-1234567890"),
    ("https://user:s3cretpw@example.com/x", "s3cretpw"),
    ("--password=hunter2", "hunter2"),
    ("PASSWORD: correcthorse", "correcthorse"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAB3NzaC1\n-----END OPENSSH PRIVATE KEY-----", "AAAAB3NzaC1"),
    ("5500-0000-0000-0004", "5500-0000-0000-0004"),
])
def test_redact_patterns(text, gone):
    out = redact(text)
    assert gone not in out
    assert redact(out) == out           # idempotent


@pytest.mark.parametrize("text", [
    "mkdir -p build", "ls -la", "order number 1234567890123", "ssh -p22 host", "phone 4155551234",
    "commit abc123", "bypass=1 is fine",
])
def test_redact_leaves_ordinary_text(text):
    assert redact(text) == text


def test_luhn_and_cards():
    assert luhn_valid("4111111111111111")
    assert not luhn_valid("4111111111111112")
    assert not luhn_valid("1234")
    assert find_card_numbers(f"x {CARD} y") == [CARD]
    assert find_card_numbers("0000000000000000") == []       # all one digit doesn't count


def test_strings_capped_at_2000(log):
    rec = log.write(kind="result", summary="x" * 5000)
    assert len(rec["summary"]) < 2100 and rec["summary"].endswith("chars cut]")
    assert log.verify()[0]


# --------------------------------------------------------------- verify detects tampering

def _filled(log, n=5):
    for i in range(n):
        log.write(kind="result", summary=f"step {i}")
    return log.path


def test_verify_detects_edited_line(log):
    p = _filled(log)
    raw = lines(p)
    rec = json.loads(raw[2])
    rec["summary"] = "nothing to see"
    raw[2] = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(b"\n".join(raw) + b"\n")
    ok, msg = log.verify()
    assert not ok and "line 3" in msg


def test_verify_detects_edited_line_with_recomputed_hash(log):
    p = _filled(log)
    raw = lines(p)
    rec = json.loads(raw[1])
    rec["summary"] = "forged"
    rec.pop("hash")
    rec["hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    raw[1] = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(b"\n".join(raw) + b"\n")
    ok, msg = log.verify()
    assert not ok and "line 3" in msg       # the next line's prev no longer matches


@pytest.mark.parametrize("idx", [0, 2])
def test_verify_detects_deleted_line(log, idx):
    p = _filled(log)
    raw = lines(p)
    del raw[idx]
    p.write_bytes(b"\n".join(raw) + b"\n")
    assert log.verify()[0] is False


def test_verify_detects_deleted_last_line(log):
    p = _filled(log)
    raw = lines(p)
    p.write_bytes(b"\n".join(raw[:-1]) + b"\n")
    ok, msg = log.verify()
    assert not ok and "newest" in msg


def test_verify_detects_reorder_and_truncation(log):
    p = _filled(log)
    raw = lines(p)
    raw[1], raw[2] = raw[2], raw[1]
    p.write_bytes(b"\n".join(raw) + b"\n")
    assert log.verify()[0] is False
    p.write_bytes(b"\n".join(lines(p)) + b"\n{\"partial")
    assert log.verify()[0] is False


def test_verify_detects_garbage_line(log):
    p = _filled(log, 2)
    with open(p, "ab") as f:
        f.write(b"not json\n")
    assert log.verify()[0] is False


def test_verify_explicit_path_and_missing(log, tmp_path):
    p = _filled(log, 3)
    assert log.verify(p)[0]
    assert log.verify(tmp_path / "nope.jsonl")[0] is True


def test_append_only_opens_with_append(log, monkeypatch):
    import os as _os
    seen = []
    real = _os.open

    def spy(path, flags, *a):
        if str(path).endswith(".jsonl"):
            seen.append(flags)
        return real(path, flags, *a)

    monkeypatch.setattr("timmy_core.safety.audit.os.open", spy)
    log.write(kind="request")
    assert seen and all(f & _os.O_APPEND for f in seen)
