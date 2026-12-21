"""Confirmation brokers. TerminalBroker is driven through an injected input function, never a real tty."""
from __future__ import annotations

import io
import time

import pytest
import yaml

from timmy_core.config import CONFIG_DIR, Config
from timmy_core.safety.confirm import ConfirmBroker, ConfirmRequest, ScriptedBroker, TerminalBroker, _tty_input
from timmy_core.safety.policy import Action, Decision, Tier


def req(tier=Tier.WIDE, rule="shell.network", tool="run_shell", args=None, source=None):
    d = Decision(tier, Action.ASK, "it talks to the network", rule, require_click=tier == Tier.DANGEROUS)
    return ConfirmRequest(tool, args or {"command": "curl https://example.com"}, d, "fetch example.com", source)


def fixed(answer):
    calls = []

    def fn(prompt, timeout_s):
        calls.append((prompt, timeout_s))
        return answer
    fn.calls = calls
    return fn


@pytest.mark.parametrize("answer,want", [("y", True), ("Y", True), ("yes", True), (" yes ", True),
                                         ("n", False), ("", False), ("no", False), ("sure", False), (None, False)])
async def test_tier2_answers(answer, want):
    b = TerminalBroker(timeout_s=5, input_fn=fixed(answer), out=io.StringIO())
    assert await b.ask(req(), 5) is want


@pytest.mark.parametrize("answer,want", [("y", False), ("Y", False), ("yes", True), ("YES", True),
                                         ("yes please", False), (None, False)])
async def test_tier3_needs_full_yes(answer, want):
    b = TerminalBroker(timeout_s=5, input_fn=fixed(answer), out=io.StringIO())
    assert await b.ask(req(Tier.DANGEROUS, "shell.rm"), 5) is want


async def test_timeout_denies_slow_input():
    def slow(prompt, timeout_s):
        time.sleep(timeout_s + 1.5)
        return "y"
    b = TerminalBroker(timeout_s=0.2, input_fn=slow, out=io.StringIO())
    t0 = time.monotonic()
    assert await b.ask(req(), 0.2) is False
    assert time.monotonic() - t0 < 1.5


async def test_input_fn_gets_prompt_and_timeout():
    fn = fixed("y")
    b = TerminalBroker(timeout_s=7, input_fn=fn, out=io.StringIO())
    await b.ask(req(), 3)
    prompt, t = fn.calls[0]
    assert t == 3 and "y/N" in prompt
    await b.ask(req(Tier.DANGEROUS, "shell.rm"))
    prompt, t = fn.calls[1]
    assert t == 7 and "yes" in prompt


async def test_render_shows_request_and_redacts():
    out = io.StringIO()
    b = TerminalBroker(timeout_s=1, input_fn=fixed(None), out=out)
    r = req(args={"command": "curl -H 'x-api-key: sk-ant-api03-ZZZZZZZZZZZZZZZZZZZZZZZZ' https://x"},
            source="web page example.com")
    assert await b.ask(r, 1) is False
    text = out.getvalue()
    assert "fetch example.com" in text and "shell.network" in text and "web page example.com" in text
    assert "sk-ant" not in text
    assert "denied" in text


async def test_exception_in_input_denies():
    def boom(prompt, timeout_s):
        raise OSError("no tty")
    b = TerminalBroker(timeout_s=1, input_fn=boom, out=io.StringIO())
    assert await b.ask(req(), 1) is False


def test_timeout_from_config():
    data = yaml.safe_load((CONFIG_DIR / "timmy.example.yaml").read_text())
    data["safety"]["confirm_timeout_sec"] = 9
    assert TerminalBroker(Config(data, {})).timeout_s == 9
    assert TerminalBroker().timeout_s == 20
    assert TerminalBroker(timeout_s=3).timeout_s == 3


def test_tty_input_without_terminal_returns_none(tmp_path):
    assert _tty_input("? ", 0.1, tty_path=str(tmp_path / "no-such-tty")) is None


async def test_scripted_broker():
    b = ScriptedBroker(default=False, answers={"shell.rm": True, "run_shell": False, "fs_write": True})
    assert await b.ask(req(Tier.DANGEROUS, "shell.rm"), 1) is True       # rule wins over tool
    assert await b.ask(req(), 1) is False                                # tool
    assert await b.ask(req(tool="fs_write", rule="fs.write.outside_workspace"), 1) is True
    assert await b.ask(req(tool="notify", rule="x"), 1) is False         # default
    assert len(b.asked) == 4 and b.asked[0].decision.rule == "shell.rm"
    assert await ScriptedBroker(default=True).ask(req(), 1) is True


def test_protocol():
    assert isinstance(ScriptedBroker(), ConfirmBroker)
    assert isinstance(TerminalBroker(timeout_s=1), ConfirmBroker)
