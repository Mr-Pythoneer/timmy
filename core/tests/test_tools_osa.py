"""AppleScript classifier, osascript runner, notify (dry run only), shortcuts tiers."""
from __future__ import annotations

import pytest

from test_tools_common import install_fake_classifier, make_ctx, simple_classifier
from timmy_core.tools import get_tool
from timmy_core.tools.base import Tier
from timmy_core.tools.osa import as_str, classify_applescript, osa_hint, run_osascript


@pytest.fixture(autouse=True)
def _classifier(monkeypatch):
    install_fake_classifier(monkeypatch, simple_classifier)


@pytest.mark.parametrize("script", [
    'tell application "Finder" to get name of every window',
    'tell application "Notes" to count notes',
    'tell application "Safari" to exists window 1',
    'set x to name of front window of application "Finder"\nreturn x',
    'tell application "Mail" to get subject of every message whose subject contains "send"',
    '-- send this later\nreturn 1 + 1',
    'set theList to {}\nrepeat with i from 1 to 3\nset end of theList to i\nend repeat',
])
def test_read_only_scripts_are_tier1(script):
    assert classify_applescript(script)[0] == Tier.CONTAINED, classify_applescript(script)


@pytest.mark.parametrize("script", [
    'tell application "Finder" to make new folder at desktop',
    'tell application "Finder" to delete file "a.txt" of desktop',
    'tell application "Finder" to move file "a" to folder "b"',
    'tell application "Notes" to set body of note 1 to "hi"',
    'tell application "System Events" to keystroke "hello"',
    'tell application "Safari" to activate',
    'tell application "Music" to play',
    'set the clipboard to "x"',
    'tell application "TextEdit" to quit',
])
def test_modifying_scripts_are_tier2(script):
    assert classify_applescript(script)[0] == Tier.WIDE, classify_applescript(script)


@pytest.mark.parametrize("script,rule", [
    ('tell application "Mail"\nset m to make new outgoing message\nsend m\nend tell', "osa.send"),
    ('tell application "Messages" to send "hi" to buddy "x"', "osa.send"),
    ('tell application "Finder" to empty the trash', "osa.empty_trash"),
    ('tell application "Finder" to empty trash', "osa.empty_trash"),
    ('tell application "System Events" to keystroke "hunter2" -- into the password field', "osa.password_field"),
    ('tell application "System Events" to tell process "X" to set value of text field 1 to "x" -- password',
     "osa.password_field"),
    ('do shell script "ls" with administrator privileges', "osa.admin"),
    ('tell application "System Settings" to activate\ntell application "System Events" to click button 1 of window 1',
     "osa.system_settings"),
])
def test_dangerous_scripts_are_tier3(script, rule):
    tier, got_rule, _ = classify_applescript(script)
    assert tier == Tier.DANGEROUS and got_rule == rule


def test_do_shell_script_goes_through_classify_shell():
    t, rule, reason = classify_applescript('do shell script "ls -la"')
    assert t == Tier.WIDE                               # shell use is at least Tier 2
    t, rule, _ = classify_applescript('do shell script "rm -rf ~/x"')
    assert t == Tier.DANGEROUS and rule == "shell.rm"
    t, rule, _ = classify_applescript('do shell script "sudo ls"')
    assert t == Tier.DANGEROUS                          # blocked by the classifier
    t, rule, _ = classify_applescript('do shell script "echo \\"rm \\" "')
    assert t == Tier.DANGEROUS                          # escaped quotes are unescaped first
    t, rule, _ = classify_applescript('set c to "ls"\ndo shell script c')
    assert t == Tier.WIDE and rule == "osa.shell_dynamic"


def test_shell_classifier_seen_with_exact_command(monkeypatch):
    seen = []

    def classify(cmd, cwd):
        seen.append(cmd)
        return Tier.READ, "r", "read", False

    install_fake_classifier(monkeypatch, classify)
    classify_applescript('do shell script "echo \\"hi\\" | wc -c"')
    assert seen == ['echo "hi" | wc -c']


def test_jxa_classification():
    assert classify_applescript("Application('Finder').windows.name()", "javascript")[0] == Tier.CONTAINED
    assert classify_applescript("var n = Application('Notes').notes.length; n", "javascript")[0] == Tier.CONTAINED
    assert classify_applescript("Application('Notes').notes[0].body = 'x'", "javascript")[0] == Tier.WIDE
    assert classify_applescript("Application('Safari').activate()", "javascript")[0] == Tier.WIDE
    assert classify_applescript("Application('Mail').send(m)", "javascript")[0] == Tier.DANGEROUS
    app = "var a = Application.currentApplication(); a.includeStandardAdditions = true; a.doShellScript('rm x')"
    assert classify_applescript(app, "javascript")[0] == Tier.DANGEROUS


def test_tool_tier_and_plain(tmp_path):
    tool = get_tool("applescript")
    ctx = make_ctx(tmp_path)
    assert tool.tier_hint({"script": 'tell application "Finder" to get name of window 1'}, ctx) == Tier.CONTAINED
    assert tool.tier_hint({"script": 'tell application "Mail" to send m'}, ctx) == Tier.DANGEROUS
    assert "Finder" in tool.plain({"script": 'tell application "Finder" to get name of window 1'})


def test_as_str_escapes():
    assert as_str('a"b\\c') == '"a\\"b\\\\c"'


async def test_run_osascript_pure_math_needs_no_app(tmp_path):
    r = await run_osascript("return 1 + 1", timeout_s=15)
    assert r["ok"] and r["output"] == "2"
    r = await run_osascript("(() => 6 * 7)()", language="javascript", timeout_s=15)
    assert r["ok"] and r["output"] == "42"


async def test_applescript_tool_runs_harmless_script_and_marks_untrusted(tmp_path):
    res = await get_tool("applescript").run({"script": 'return "hello" & " there"'}, make_ctx(tmp_path))
    assert res.ok and res.output == "hello there"
    assert res.untrusted and res.source == "applescript"
    res = await get_tool("applescript").run({"script": "error \"boom\" number 42"}, make_ctx(tmp_path))
    assert not res.ok and "boom" in res.output


def test_osa_hints():
    assert "Automation" in osa_hint("execution error: Not authorized to send Apple events to Finder. (-1743)")
    assert "Accessibility" in osa_hint("osascript is not allowed assistive access. (-25211)")
    assert osa_hint("all good") is None


async def test_notify_only_in_dry_run(tmp_path):
    tool = get_tool("notify")
    res = await tool.run({"title": "Timmy", "text": "hi"}, make_ctx(tmp_path, dry_run=True))
    assert res.ok and res.data["dry_run"]
    assert tool.tier_hint({"title": "a", "text": "b"}, make_ctx(tmp_path)) == Tier.CONTAINED


async def test_shortcuts_allowlist_tier(tmp_path):
    tool = get_tool("shortcuts_run")
    assert tool.tier_hint({"name": "Make GIF"}, make_ctx(tmp_path)) == Tier.WIDE
    ctx = make_ctx(tmp_path, tools={"shortcuts_allowlist": ["Make GIF"]})
    assert tool.tier_hint({"name": "Make GIF"}, ctx) == Tier.CONTAINED
    res = await tool.run({"name": "Make GIF", "input": "x"}, make_ctx(tmp_path, dry_run=True))
    assert res.ok and res.data["dry_run"]


@pytest.mark.parametrize("script", [
    'tell application "Reminders" to complete reminder 1',
    'say "hello"',
    'tell application "Music"\n  frobnicate\nend tell',
])
def test_unknown_app_commands_are_tier2(script):
    tier, rule, _ = classify_applescript(script)
    assert tier == Tier.WIDE and rule == "osa.unknown"
