"""Crash recovery (recovery.py): the conversation survives, nothing is repeated, no helper is left running."""
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time

import psutil
import pytest

from timmy_core.recovery import SessionStore, drop_child, note_child, reap_orphans

T = {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}


def store(tmp_path, now=1000.0, **kw):
    return SessionStore(tmp_path / "session.json", clock=lambda: now, **kw)


def test_conversation_survives_a_restart(tmp_path):
    s = store(tmp_path)
    s.begin("hi"); s.end(list(T))
    assert store(tmp_path, 1100).load() == (list(T), None)
    assert stat.S_IMODE((tmp_path / "session.json").stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["session.json"]


def test_an_interrupted_request_is_explained_not_repeated(tmp_path):
    s = store(tmp_path)
    s.end(list(T)); s.begin("write a note"); s.step("notes_add")
    history, running = store(tmp_path).load()
    assert running == {"text": "write a note", "steps": ["notes_add"]}
    assert history[:2] == list(T) and history[2] == {"role": "user", "content": "write a note"}
    assert "crashed" in history[3]["content"] and "notes_add" in history[3]["content"]
    assert store(tmp_path).load()[1] is None      # told once, not at every start


def test_old_or_broken_files_are_ignored(tmp_path):
    store(tmp_path).end(list(T))
    assert store(tmp_path, 1000 + 31 * 60).load() == ([], None)
    assert not (tmp_path / "session.json").exists()
    for junk in ("{", "[]", '{"at": "x"}', '{"at": 1000, "running": {}}', '{"at": 1000, "history": [3]}'):
        (tmp_path / "session.json").write_text(junk)
        assert store(tmp_path).load() == ([], None)


def test_secrets_are_not_written(tmp_path):
    s = store(tmp_path)
    s.begin("my card is 4111 1111 1111 1111")
    s.end([{"role": "user", "content": "password=hunter2secret"}])
    s.begin("card 4111 1111 1111 1111 again")
    raw = (tmp_path / "session.json").read_text()
    assert "4111" not in raw and "hunter2" not in raw


def test_forget_and_unwritable_disk(tmp_path):
    s = store(tmp_path)
    s.end(list(T)); s.forget(); s.forget()
    assert not (tmp_path / "session.json").exists()
    (tmp_path / "file").write_text("")
    SessionStore(tmp_path / "file" / "session.json").begin("x")      # logs, doesn't raise


OWNER = textwrap.dedent("""
    import subprocess, sys, time
    from pathlib import Path
    from timmy_core.recovery import note_child
    # a leader with a worker in its group, like llama-server's router
    p = subprocess.Popen(["/bin/sh", "-c", "sleep 300 & sleep 300"], start_new_session=True)
    time.sleep(0.3)
    note_child(Path(sys.argv[1]), p.pid, "llama-server", group=True)
    print(p.pid, flush=True)
    time.sleep(300)
""")


def group(pid):
    out = []
    for p in psutil.process_iter():
        try:
            if os.getpgid(p.pid) == pid and p.status() != psutil.STATUS_ZOMBIE:
                out.append(p.pid)
        except (psutil.Error, OSError):
            pass
    return out


@pytest.fixture
def owner(tmp_path):
    o = subprocess.Popen([sys.executable, "-c", OWNER, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    pid = int(o.stdout.readline())
    yield o, pid
    o.kill(); o.wait()
    if group(pid):
        os.killpg(pid, signal.SIGKILL)


def test_helpers_of_a_living_core_are_left_alone(tmp_path, owner):
    assert reap_orphans(tmp_path) == [] and len(group(owner[1])) == 3


@pytest.mark.parametrize("leader_dead", [False, True])
def test_helpers_of_a_killed_core_are_stopped(tmp_path, owner, leader_dead):
    o, pid = owner
    o.kill(); o.wait()
    assert len(group(pid)) == 3
    if leader_dead:
        os.kill(pid, signal.SIGKILL); time.sleep(0.2)
    assert reap_orphans(tmp_path) == [f"llama-server {pid}"]
    assert group(pid) == [] and list((tmp_path / "children").iterdir()) == []


def test_a_reused_pid_is_never_touched(tmp_path):
    p = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        (tmp_path / "children").mkdir()
        (tmp_path / "children" / "1.json").write_text(json.dumps({
            "owner": {"pid": 999999, "started": 1.0},
            "children": [{"pid": p.pid, "started": time.time() + 50, "kind": "llama-server", "group": True}]}))
        reap_orphans(tmp_path)
        assert p.poll() is None
    finally:
        p.kill(); p.wait()


def test_note_and_drop(tmp_path):
    note_child(tmp_path, os.getpid(), "x", group=False)
    f = tmp_path / "children" / f"{os.getpid()}.json"
    assert f.exists()
    drop_child(tmp_path, os.getpid())
    assert not f.exists()
