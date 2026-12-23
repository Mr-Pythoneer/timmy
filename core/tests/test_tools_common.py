"""Shared fakes for the tool tests, plus registry/base tests.

Everything here runs inside pytest's tmp_path. The fakes stand in for the
safety module (FakePolicy, fake classify_shell) and the bridge (FakeBridge).
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from timmy_core.config import Config
from timmy_core.tools import ALL_TOOLS, get_tool, tools_for
from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, check_args, truncate


# ---------------------------------------------------------------- fakes

def _under(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


class FakePolicy:
    """path_tier / is_blocked_read like the contract describes, nothing else."""

    def __init__(self, workspace: Path, blocked: tuple[Path, ...] = ()):
        self.workspace = Path(workspace).resolve()
        self.blocked = tuple(Path(b).resolve() for b in blocked)
        self.calls: list[tuple] = []

    def is_blocked_read(self, path: Path) -> bool:
        self.calls.append(("is_blocked_read", Path(path)))
        return any(_under(Path(path), b) for b in self.blocked)

    def path_tier(self, path: Path, *, write: bool) -> tuple[Tier, str]:
        self.calls.append(("path_tier", Path(path), write))
        if not write:
            return Tier.READ, "read"
        if _under(Path(path).resolve(), self.workspace):
            return Tier.CONTAINED, "write inside workspace"
        return Tier.WIDE, "write outside workspace"


class PermissivePolicy(FakePolicy):
    """A broken policy that blocks nothing: the tools' own blocklist must still hold."""

    def is_blocked_read(self, path: Path) -> bool:
        return False


class FakeBridgeError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class FakeBridge:
    """Async methods named like BridgeClient's. responses[method] = dict or exception."""

    def __init__(self, responses: dict | None = None):
        self.responses = responses or {}
        self.calls: list[tuple[str, dict]] = []

    def _answer(self, method: str, **kw):
        self.calls.append((method, kw))
        r = self.responses.get(method, {})
        if isinstance(r, Exception):
            raise r
        return r

    async def ping(self):
        return self._answer("ping")

    async def permissions(self):
        return self._answer("permissions")

    async def ax_tree(self, **kw):
        return self._answer("ax_tree", **kw)

    async def ax_act(self, **kw):
        return self._answer("ax_act", **kw)

    async def screenshot(self, **kw):
        return self._answer("screenshot", **kw)

    async def ocr(self, **kw):
        return self._answer("ocr", **kw)

    async def input_click(self, **kw):
        return self._answer("input_click", **kw)

    async def input_type(self, **kw):
        return self._answer("input_type", **kw)

    async def input_key(self, **kw):
        return self._answer("input_key", **kw)

    async def input_scroll(self, **kw):
        return self._answer("input_scroll", **kw)

    async def user_idle_s(self):
        return 10.0


def make_cfg(tmp_path: Path, tools: dict | None = None, blocklist: list[str] | None = None) -> Config:
    data = {
        "paths": {"home": str(tmp_path / ".timmy"), "models_root": str(tmp_path / "models"),
                  "workspace": str(tmp_path / "ws")},
        "safety": {"read_blocklist": blocklist or []},
        "tools": tools or {},
    }
    return Config(data=data, catalog={"models": {}})


def make_ctx(tmp_path: Path, *, dry_run: bool = False, bridge=None, policy=None, tools: dict | None = None,
             blocklist: list[str] | None = None, session: str = "test") -> ToolContext:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = make_cfg(tmp_path, tools, blocklist)
    return ToolContext(cfg=cfg, policy=policy if policy is not None else FakePolicy(ws),
                       audit=None, workspace=ws, dry_run=dry_run, bridge=bridge, session=session,
                       quarantine_root=tmp_path / "quarantine")


def install_fake_classifier(monkeypatch, fn) -> None:
    """Make timmy_core.safety.policy.classify_shell = fn, whether or not safety exists yet."""
    try:
        import timmy_core.safety.policy as pol  # noqa: F401
    except ImportError:
        pkg = types.ModuleType("timmy_core.safety")
        pkg.__path__ = []  # type: ignore[attr-defined]
        pol = types.ModuleType("timmy_core.safety.policy")
        pol.Tier = Tier  # type: ignore[attr-defined]
        pkg.policy = pol  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "timmy_core.safety", pkg)
        monkeypatch.setitem(sys.modules, "timmy_core.safety.policy", pol)
    monkeypatch.setattr(pol, "classify_shell", fn, raising=False)


def simple_classifier(cmd: str, cwd: Path):
    """A tiny stand-in: rm -> 3, sudo -> blocked, curl -> 2, else 0."""
    if "sudo" in cmd:
        return Tier.DANGEROUS, "shell.sudo", "sudo", True
    if "rm " in cmd or cmd.strip() == "rm":
        return Tier.DANGEROUS, "shell.rm", "permanent delete", False
    if "curl" in cmd:
        return Tier.WIDE, "shell.network", "network", False
    return Tier.READ, "shell.read", "read-only", False


@pytest.fixture
def fake_classifier(monkeypatch):
    install_fake_classifier(monkeypatch, simple_classifier)
    return simple_classifier


SAMPLE_ARGS = {
    "final_answer": {"summary": "done", "verified": ["a"], "not_verified": []},
    "run_shell": {"command": "echo hi"},
    "fs_read": {"path": "a.txt"},
    "fs_list": {},
    "fs_write": {"path": "a.txt", "content": "changed"},
    "ui_tree": {},
    "ui_act": {"ref": "1"},
    "fs_search": {"query": "a"},
    "open_app": {"name": "Calculator"},
    "applescript": {"script": "return 1"},
    "fs_trash": {"path": "a.txt"},
    "fs_move": {"src": "a.txt", "dst": "b.txt"},
    "fs_copy": {"src": "a.txt", "dst": "b.txt"},
    "window_manage": {"action": "list"},
    "screenshot": {},
    "input_click": {"x": 1, "y": 2},
    "input_type": {"text": "hello"},
    "input_key": {"keys": "return"},
    "clipboard_read": {},
    "clipboard_write": {"text": "x"},
    "open_url": {"url": "https://example.com"},
    "notify": {"title": "t", "text": "x"},
    "system_info": {"what": "memory"},
    "ocr": {"path": "a.png"},
    "input_scroll": {"dy": 3},
    "shortcuts_run": {"name": "Nope"},
    "read_notes": {},
    "write_note": {"text": "x"},
    # Phase 3 (docs/phase3-contracts.md): browser tools, web_search, look
    "browser_open": {"url": "https://example.com"},
    "browser_snapshot": {},
    "browser_read": {},
    "browser_click": {"ref": "e1"},
    "browser_type": {"ref": "e2", "text": "hello"},
    "browser_press": {"key": "Enter"},
    "browser_scroll": {"dy": 300},
    "browser_back": {},
    "browser_tabs": {},
    "browser_wait_for": {"text": "Done"},
    "browser_screenshot": {},
    "browser_download": {"ref_or_url": "https://example.com/a.pdf"},
    "web_search": {"query": "snails"},
    "look": {"question": "what is on screen?"},
    "activate_skill": {"name": "math"},
    "find_tools": {"query": "clipboard"},
}

CONTRACT_NAMES = {
    "run_shell", "applescript", "shortcuts_run", "open_app", "open_url", "fs_list", "fs_read", "fs_write",
    "fs_move", "fs_copy", "fs_trash", "fs_search", "clipboard_read", "clipboard_write", "notify", "system_info",
    "window_manage", "ui_tree", "ui_act", "screenshot", "ocr", "input_click", "input_type", "input_key",
    "input_scroll", "read_notes", "write_note", "final_answer",
    "browser_open", "browser_snapshot", "browser_read", "browser_click", "browser_type", "browser_press",
    "browser_scroll", "browser_back", "browser_tabs", "browser_wait_for", "browser_screenshot",
    "browser_download", "web_search", "look",
    "activate_skill", "find_tools",     # Phase 4: skill drawers
}


# ---------------------------------------------------------------- registry

def test_registry_has_exactly_the_contract_tools():
    assert set(ALL_TOOLS) == CONTRACT_NAMES
    assert set(SAMPLE_ARGS) == CONTRACT_NAMES


def test_schemas_are_openai_function_format():
    for name, tool in ALL_TOOLS.items():
        s = tool.schema()
        assert s["type"] == "function"
        fn = s["function"]
        assert fn["name"] == name and fn["description"]
        assert fn["parameters"]["type"] == "object"
        for req in fn["parameters"].get("required", []):
            assert req in fn["parameters"]["properties"], (name, req)
        json.dumps(s)
        assert tool.category in {"os", "files", "ui", "web", "meta"}
        assert tool.timeout_s > 0 and tool.output_cap > 0


def test_get_tool():
    assert get_tool("run_shell").name == "run_shell"
    assert get_tool("nope") is None


def test_tools_for_is_stable_limited_and_keeps_final_answer():
    a = [t.name for t in tools_for({"os", "files", "ui", "meta"})]
    b = [t.name for t in tools_for({"meta", "ui", "files", "os"})]
    assert a == b and len(a) == 10
    assert a[0] == "final_answer"
    files = [t.name for t in tools_for({"files"}, limit=20)]
    assert files[0] == "final_answer"
    assert set(files) - {"final_answer"} == {"fs_list", "fs_read", "fs_write", "fs_move", "fs_copy", "fs_trash", "fs_search"}
    assert len(tools_for({"os", "files", "ui", "meta"}, limit=3)) == 3
    web = [t.name for t in tools_for({"web"})]
    assert web[0] == "final_answer" and web[1:7] == ["browser_open", "browser_snapshot", "browser_click",
                                                     "browser_type", "browser_read", "web_search"]


# ---------------------------------------------------------------- base helpers

def test_truncate_keeps_head_and_tail():
    text = "H" * 5000 + "T" * 5000
    out = truncate(text, 1000)
    assert out.startswith("HHH") and out.endswith("TTT")
    assert "chars cut" in out and len(out) <= 1000
    cut = int(out.split("[… ")[1].split(" chars")[0])
    assert cut == len(text) - out.count("H") - out.count("T")
    assert truncate("short", 1000) == "short"


def test_check_args_coerces_and_validates():
    schema = {"type": "object", "properties": {
        "n": {"type": "integer", "default": 1}, "b": {"type": "boolean"},
        "m": {"type": "string", "enum": ["a", "b"]}, "s": {"type": "string"}}, "required": ["s"]}
    out, err = check_args(schema, {"s": "x", "n": "5", "b": "true", "junk": 1})
    assert err is None and out == {"s": "x", "n": 5, "b": True}
    _, err = check_args(schema, {"n": 1})
    assert "missing required" in err
    _, err = check_args(schema, {"s": "x", "m": "z"})
    assert "must be one of" in err
    _, err = check_args(schema, {"s": 3})
    assert "should be a string" in err


async def test_bad_args_give_a_clean_error(tmp_path):
    res = await get_tool("fs_read").run({}, make_ctx(tmp_path))
    assert not res.ok and "missing required" in res.output


async def test_exceptions_become_results(tmp_path):
    class Boom(Tool):
        name, description, category = "boom", "x", "meta"

        def tier_hint(self, args, ctx):
            return Tier.READ

        def plain(self, args):
            return "Boom."

        async def _run(self, args, ctx):
            raise RuntimeError("kaput")

    res = await Boom().run({}, make_ctx(tmp_path))
    assert not res.ok and "kaput" in res.output


async def test_output_is_capped(tmp_path):
    class Big(Tool):
        name, description, category, output_cap = "big", "x", "meta", 500

        def tier_hint(self, args, ctx):
            return Tier.READ

        def plain(self, args):
            return "Big."

        async def _run(self, args, ctx):
            return ToolResult(ok=True, output="x" * 10_000)

    res = await Big().run({}, make_ctx(tmp_path))
    assert len(res.output) <= 500 and "chars cut" in res.output


# ---------------------------------------------------------------- every tool: dry run, plain, tier

async def test_every_tool_dry_run_does_nothing(tmp_path, fake_classifier):
    ctx = make_ctx(tmp_path, dry_run=True, bridge=FakeBridge())
    (ctx.workspace / "a.txt").write_text("original")
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    for name, tool in ALL_TOOLS.items():
        res = await tool.run(SAMPLE_ARGS[name], ctx)
        assert res.ok, (name, res.output)
        assert res.data and res.data.get("dry_run") is True, name
        assert "dry run" in res.output
    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert before == after
    assert (ctx.workspace / "a.txt").read_text() == "original"
    assert ctx.bridge.calls == []


def test_every_tool_has_plain_and_tier(tmp_path, fake_classifier):
    ctx = make_ctx(tmp_path)
    for name, tool in ALL_TOOLS.items():
        s = tool.plain(SAMPLE_ARGS[name])
        assert isinstance(s, str) and s and "\n" not in s, name
        t = tool.tier_hint(SAMPLE_ARGS[name], ctx)
        assert int(t) in (0, 1, 2, 3), name


def test_tier_hints_never_raise_on_garbage(tmp_path, fake_classifier):
    ctx = make_ctx(tmp_path)
    for tool in ALL_TOOLS.values():
        t = tool.tier_hint({}, ctx)
        assert int(t) in (0, 1, 2, 3)
