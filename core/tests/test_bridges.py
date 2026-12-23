"""Every app bridge, without touching a single app: scripts are compiled against the app's own dictionary, programs are
only checked for being there. Nothing is launched and no permission is asked for."""
from __future__ import annotations

import importlib
import inspect
import os
import re
import subprocess

import pytest

from timmy_core import bridges
from timmy_core.bridges import lib
from timmy_core.skills.catalog import NAME_RE

NAMES = bridges.names()
MODS = {n: importlib.import_module(f"timmy_core.bridges.{n}") for n in NAMES}
CASES = [(n, t) for n in NAMES for t in MODS[n].bridge.tools]


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch, tmp_path):
    monkeypatch.setenv("TIMMY_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setattr(lib, "_policy", None)


def installed(name) -> bool:
    try:
        return bool(MODS[name].bridge.path)
    except lib.BridgeError:
        return False


@pytest.mark.parametrize("name", NAMES)
def test_shape(name):
    m, b = MODS[name], MODS[name].bridge
    assert b.about and len(b.about) < 700 and 1 <= len(b.tools) <= 8
    assert set(m.SAMPLES) == set(b.tools), "SAMPLES needs one set of arguments per tool"
    assert NAME_RE.fullmatch(bridges.drawer_of(name))
    for t, (fn, _) in b.tools.items():
        assert len(f"mcp__{bridges.drawer_of(name)}__{t}") <= 64
        assert len(fn.__doc__) < 260 and all(p.annotation is not inspect.Parameter.empty for p in inspect.signature(fn).parameters.values())
    src = inspect.getsource(m)
    assert not re.search(r"\bsubprocess\b|\bos\.system\b|shell=True|do shell script|do script|do javascript|\beval\(|\bexec\(", src, re.I), \
        "bridges run programs through lib.run and never run code they were given"
    assert not re.search(r"osa\(\s*f['\"]", src), "never format values into a script; pass them as arguments"


@pytest.mark.parametrize("name,tool", CASES)
def test_every_tool_builds_a_valid_call(name, tool, monkeypatch, tmp_path):
    if not installed(name):
        pytest.skip("not installed here")
    m, b = MODS[name], MODS[name].bridge
    fn, tier = b.tools[tool]
    did = []

    def fake_exec(argv, *, stdin=None, timeout, cwd=None):
        assert all(isinstance(a, str) for a in argv) and os.path.exists(argv[0]), argv[0]
        if stdin is not None:
            r = subprocess.run(["/usr/bin/osacompile", "-o", str(tmp_path / "x.scpt"), "-"], input=stdin, capture_output=True, text=True, timeout=30)
            assert r.returncode == 0, f"{r.stderr}\n{stdin}"
        did.append(argv)
        return "", "", 0
    monkeypatch.setattr(lib, "_exec", fake_exec)
    monkeypatch.setattr(lib.Bridge, "running", lambda self: True)
    monkeypatch.setattr(lib.Bridge, "launch", lambda self: None)
    monkeypatch.setattr(lib, "http_json", lambda url, body=None, **k: did.append(url) or {})
    if hasattr(m, "http_json"):
        monkeypatch.setattr(m, "http_json", lib.http_json)
    if hasattr(m, "setup"):
        m.setup(lib.workspace())             # makes the files its SAMPLES name
    try:
        out = fn(**m.SAMPLES[tool])
    except lib.BridgeError:
        return                               # a plain message is a fine answer to an app that says nothing
    assert isinstance(lib.clip(out), str)
