"""run_shell: harmless commands only (echo, pwd, seq, sleep)."""
from __future__ import annotations

import os
import sys
import time

import psutil

from test_tools_common import install_fake_classifier, make_ctx
from timmy_core.tools import get_tool
from timmy_core.tools.base import Tier
from timmy_core.tools.shell import scrubbed_env

shell = get_tool("run_shell")


async def test_echo_merges_output_and_reports_exit_code(tmp_path):
    ctx = make_ctx(tmp_path)
    res = await shell.run({"command": "echo out; echo err 1>&2"}, ctx)
    assert res.ok
    assert "out" in res.output and "err" in res.output and "[exit 0]" in res.output
    assert res.untrusted and res.source == "shell"
    assert res.data["exit_code"] == 0 and res.data["timed_out"] is False


async def test_nonzero_exit_is_not_ok(tmp_path):
    res = await shell.run({"command": "echo nope; exit 3"}, make_ctx(tmp_path))
    assert not res.ok and res.data["exit_code"] == 3 and "[exit 3]" in res.output


async def test_cwd_defaults_to_workspace_and_relative_cwd(tmp_path):
    ctx = make_ctx(tmp_path)
    res = await shell.run({"command": "pwd"}, ctx)
    assert os.path.realpath(res.output.splitlines()[0]) == os.path.realpath(ctx.workspace)
    (ctx.workspace / "sub").mkdir()
    res = await shell.run({"command": "pwd", "cwd": "sub"}, ctx)
    assert os.path.realpath(res.output.splitlines()[0]) == os.path.realpath(ctx.workspace / "sub")
    res = await shell.run({"command": "pwd", "cwd": "missing"}, ctx)
    assert not res.ok and "not a directory" in res.output


async def test_zsh_runs_without_user_rc_files(tmp_path):
    res = await shell.run({"command": "echo $ZSH_NAME; [[ -o rcs ]] && echo rcs-on || echo rcs-off"},
                          make_ctx(tmp_path))
    assert "zsh" in res.output and "rcs-off" in res.output


async def test_env_is_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMMY_TEST_TOKEN", "s3cret")
    monkeypatch.setenv("TIMMY_TEST_API_KEY", "s3cret")
    monkeypatch.setenv("TIMMY_TEST_PLAIN", "visible")
    res = await shell.run({"command": "echo ${TIMMY_TEST_TOKEN:-gone} ${TIMMY_TEST_API_KEY:-gone} $TIMMY_TEST_PLAIN"},
                          make_ctx(tmp_path))
    assert "gone gone visible" in res.output
    env = scrubbed_env()
    assert "TIMMY_TEST_TOKEN" not in env and env["PAGER"] == "cat"


async def test_timeout_kills_the_whole_process_group(tmp_path):
    ctx = make_ctx(tmp_path)
    marker = f"timmy-test-{os.getpid()}-{time.time_ns()}"
    pidfile = tmp_path / "child.pid"
    t0 = time.monotonic()
    # a background child plus a foreground sleep; both must die
    res = await shell.run({"command": f"(exec -a {marker} sleep 30) & echo $! > {pidfile}; sleep 30",
                           "timeout_s": 1}, ctx)
    elapsed = time.monotonic() - t0
    assert not res.ok and res.data["timed_out"] is True
    assert "timeout" in res.output
    assert elapsed < 10
    child = int(pidfile.read_text().strip())
    for _ in range(20):
        if not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE:
            break
        time.sleep(0.1)
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE


async def test_background_child_does_not_hang_after_exit(tmp_path):
    t0 = time.monotonic()
    res = await shell.run({"command": "sleep 20 & echo started", "timeout_s": 15}, make_ctx(tmp_path))
    assert res.ok and "started" in res.output
    assert time.monotonic() - t0 < 8


async def test_timeout_is_clamped():
    assert shell.run_timeout({"timeout_s": 10_000}) == 300
    assert shell.run_timeout({}) == 30
    assert shell.run_timeout({"timeout_s": 0.01}) == 1


async def test_big_output_is_truncated_head_and_tail(tmp_path):
    res = await shell.run({"command": "seq 1 50000"}, make_ctx(tmp_path))
    assert res.ok
    assert len(res.output) <= shell.output_cap
    assert res.output.startswith("1\n2\n3")
    assert "chars cut" in res.output and "[exit 0]" in res.output and "50000" in res.output


def test_tier_hint_uses_classify_shell(tmp_path, monkeypatch):
    seen = []

    def classify(cmd, cwd, **_kw):
        seen.append((cmd, cwd))
        return {"ls": (Tier.READ, "r", "read", False), "sudo ls": (Tier.DANGEROUS, "shell.sudo", "sudo", True),
                "curl x": (Tier.WIDE, "n", "net", False)}[cmd]

    install_fake_classifier(monkeypatch, classify)
    ctx = make_ctx(tmp_path)
    assert shell.tier_hint({"command": "ls"}, ctx) == Tier.READ
    assert shell.tier_hint({"command": "curl x"}, ctx) == Tier.WIDE
    assert shell.tier_hint({"command": "sudo ls"}, ctx) == Tier.DANGEROUS
    assert seen[0][1] == ctx.workspace.resolve() or seen[0][1] == ctx.workspace


def test_tier_hint_is_wide_without_or_with_broken_classifier(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    monkeypatch.setitem(sys.modules, "timmy_core.safety.policy", None)  # import -> ImportError
    assert shell.tier_hint({"command": "ls"}, ctx) == Tier.WIDE
    monkeypatch.delitem(sys.modules, "timmy_core.safety.policy")

    def broken(cmd, cwd):
        raise ValueError("bad")

    install_fake_classifier(monkeypatch, broken)
    assert shell.tier_hint({"command": "ls"}, ctx) == Tier.WIDE


def test_plain_suggests_trash_for_rm():
    assert "fs_trash" in shell.plain({"command": "rm -rf build"})
    assert "fs_trash" not in shell.plain({"command": "echo rmdir-ish"})
    assert shell.plain({"command": "ls"}).endswith(".")
