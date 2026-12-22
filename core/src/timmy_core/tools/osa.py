"""AppleScript / JXA, notifications and Shortcuts.

``classify_applescript`` is the heuristic the contract asks for:
Tier 1 read-only (get, count, name of, exists), Tier 2 anything that sets,
makes, deletes, moves, clicks, types or uses ``do shell script`` (whose text also
goes through ``classify_shell``), Tier 3 sending (mail/messages), permanent
deletes, emptying the Trash, typing into password fields, admin privileges and
changing System Settings.
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .base import Tier, Tool, ToolContext, ToolResult, params, short, tool_cfg
from .shell import run_process, scrubbed_env


# ---------------------------------------------------------------- running osascript

def as_str(s: object) -> str:
    """Quote a Python value as an AppleScript string literal."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


_ERR_HINTS = [
    (re.compile(r"-1743|not authori[sz]ed to send apple events", re.I),
     "macOS blocked it: Timmy needs the Automation permission for that app "
     "(System Settings → Privacy & Security → Automation). Ask the user to allow it."),
    (re.compile(r"-1719|-25211|assistive access|not allowed assistive", re.I),
     "macOS blocked it: this needs the Accessibility permission "
     "(System Settings → Privacy & Security → Accessibility). Ask the user to allow it."),
    (re.compile(r"-1728|can.t get", re.I),
     "The thing the script refers to doesn't exist (wrong app, window or item name?)."),
]


def osa_hint(output: str) -> str | None:
    for rx, hint in _ERR_HINTS:
        if rx.search(output):
            return hint
    return None


async def run_osascript(script: str, *, language: str = "applescript", timeout_s: float = 30,
                        cwd: Path | None = None) -> dict:
    """Run a script through osascript (script on stdin). Returns run_process()'s dict plus "ok"."""
    lang = "JavaScript" if language.lower() in ("javascript", "jxa", "js") else "AppleScript"
    r = await run_process(["/usr/bin/osascript", "-l", lang, "-"],
                          cwd=cwd or Path.home(), env=scrubbed_env(), timeout_s=timeout_s,
                          stdin_data=script.encode("utf-8"))
    r["ok"] = (not r["timed_out"]) and r["exit_code"] == 0
    r["output"] = r["output"].rstrip("\n")
    return r


# ---------------------------------------------------------------- classifier

def _strip_as(script: str) -> str:
    """AppleScript code with string literals and comments blanked out."""
    out, i, n = [], 0, len(script)
    while i < n:
        c = script[i]
        if c == '"':
            j = i + 1
            while j < n and script[j] != '"':
                j += 2 if script[j] == "\\" else 1
            out.append('""')
            i = j + 1
        elif script.startswith("(*", i):
            j = script.find("*)", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        elif script.startswith("--", i) or (c == "#" and (i == 0 or script[i - 1] in "\n\r")):
            j = script.find("\n", i)
            i = n if j < 0 else j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _strip_js(script: str) -> str:
    out, i, n = [], 0, len(script)
    while i < n:
        c = script[i]
        if c in "\"'`":
            j = i + 1
            while j < n and script[j] != c:
                j += 2 if script[j] == "\\" else 1
            out.append(c + c)
            i = j + 1
        elif script.startswith("//", i):
            j = script.find("\n", i)
            i = n if j < 0 else j
        elif script.startswith("/*", i):
            j = script.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), s)


_AS_SHELL = re.compile(r'do\s+shell\s+script\s+"((?:[^"\\]|\\.)*)"(\s*&)?', re.I)
_AS_SHELL_ANY = re.compile(r"do\s+shell\s+script", re.I)
_JS_SHELL = re.compile(r"""doShellScript\s*\(\s*(["'])((?:(?!\1)[^\\]|\\.)*)\1\s*([,)])""")
_JS_SHELL_ANY = re.compile(r"doShellScript\s*\(")

_AS_T3 = [
    (re.compile(r"\bsend\b", re.I), "osa.send", "sends a message or mail"),
    (re.compile(r"\bempty\s+(the\s+)?trash\b", re.I), "osa.empty_trash", "empties the Trash (permanent delete)"),
    (re.compile(r"\bdelete\b[^\n]*\bpermanently\b|\bpermanently\b[^\n]*\bdelete\b", re.I),
     "osa.delete_permanent", "deletes permanently"),
    (re.compile(r"administrator\s+privileges", re.I), "osa.admin", "asks for administrator privileges"),
]
_AS_T2_VERBS = re.compile(
    r"\b(make|delete|move|duplicate|close|quit|save|rename|erase|eject|restart|shut\s+down|log\s+out|"
    r"keystroke|key\s+code|key\s+down|click|perform\s+action|select|open|launch|activate|reopen|print|"
    r"import|export|run\s+script|do\s+javascript|do\s+script|write|set\s+eof|mount|reveal|update|"
    r"play|pause|playpause|next\s+track|previous\s+track|add|remove|create|lock|unlock|sleep|"
    r"set\s+the\s+clipboard\s+to|set\s+volume|display\s+dialog|choose\s+from\s+list)\b", re.I)
# "set <something> of <object> to …" changes an object; "set x to …" only sets a variable.
_AS_SET_PROP = re.compile(r"\bset\s+(?!(?:the\s+)?(?:end|beginning|item\s+\d+|text\s+item\s+delimiters)\s+of\b)"
                          r"(?:(?!\bto\b)[^\n])+?\bof\b[^\n]*?\bto\b", re.I)
_PASSWORD = re.compile(r"secure\s+text\s+field|password|passcode|\bAXSecureTextField\b", re.I)
_SETTINGS_APP = re.compile(r'application\s+"(System Settings|System Preferences)"|'
                           r"com\.apple\.(systempreferences|settings)|"
                           r'process\s+"(System Settings|System Preferences)"', re.I)

# Statement words that don't change anything. A statement starting with any other
# word (an app command we don't know) counts as Tier 2: unknown -> ask.
_AS_SAFE_STATEMENTS = {
    "set", "get", "count", "return", "if", "else", "end", "repeat", "tell", "try", "on", "error", "exit",
    "copy", "log", "delay", "considering", "ignoring", "with", "using", "local", "global", "property",
    "script", "exists", "the", "my", "its", "beep", "then", "of", "to", "and", "or", "not", "is", "as",
    "first", "last", "every", "some", "item", "items", "name", "names", "properties", "contents", "text",
    "path", "posix", "info", "list", "current", "date", "time", "string", "number", "integer", "real",
    "do", "display", "considering", "timeout", "transaction", "continue", "run",
}
_AS_TELL_TO = re.compile(r'\btell\s+(?:application|app|process)\s+""\s+to\s+(\w+)', re.I)


def _as_unknown_statement(code: str) -> str | None:
    words = []
    for line in code.splitlines():
        m = re.match(r"\s*([A-Za-z_]\w*)", line)
        if m:
            words.append(m.group(1))
    words += _AS_TELL_TO.findall(code)
    for w in words:
        if w.lower() not in _AS_SAFE_STATEMENTS:
            return w
    return None


_JS_T3 = [
    (re.compile(r"\beval\b|\bFunction\b|\bObjC\b|\bconstructor\b|\$\s*[.(\[]|[\w)\]]\s*\[\s*(?!\d+\s*\])[^\]\s]"),
     "osa.dynamic_script", "builds names or code at run time"),
    (re.compile(r"\.send\s*\("), "osa.send", "sends a message or mail"),
    (re.compile(r"emptyTrash|\.empty\s*\("), "osa.empty_trash", "empties the Trash (permanent delete)"),
    (re.compile(r"administratorPrivileges"), "osa.admin", "asks for administrator privileges"),
]
_JS_T2 = re.compile(
    r"\.(make|delete|move|duplicate|close|quit|save|open|activate|launch|reopen|keystroke|keyCode|"
    r"click|select|print|doJavaScript|doScript|setTheClipboardTo|write|reveal|eject|restart|shutDown|"
    r"logOut|sleep|play|pause|playpause|nextTrack|previousTrack|add|remove|setVolume|displayDialog|"
    r"performAction|perform|import|export|runScript)\s*\(|ObjC\.|\$\.NS|\.\w+(?:\(\))?\s*=(?!=)")


def _shell_tier(cmd: str, cwd: Path | None) -> tuple[Tier, str, str]:
    try:
        from timmy_core.safety.policy import classify_shell
    except ImportError:
        return Tier.WIDE, "osa.shell_unclassified", "runs a shell command (classifier unavailable)"
    try:
        tier, rule, reason, blocked = classify_shell(cmd, cwd or Path.home())
    except Exception as e:
        return Tier.WIDE, "osa.shell_classifier_error", f"classifier error: {e}"
    tier = Tier(int(tier))
    if blocked:
        return Tier.DANGEROUS, rule, f"runs a blocked shell command: {reason}"
    return max(tier, Tier.WIDE), rule, f"runs the shell command `{short(cmd, 60)}`: {reason}"


def classify_applescript(script: str, language: str = "applescript",
                         cwd: Path | None = None) -> tuple[Tier, str, str]:
    """Heuristic tier for an AppleScript/JXA script -> (tier, rule, reason)."""
    js = language.lower() in ("javascript", "jxa", "js")
    code = _strip_js(script) if js else _strip_as(script)
    best: tuple[Tier, str, str] = (Tier.CONTAINED, "osa.read", "reads from apps (get/count/exists)")
    if js:
        best = (Tier.WIDE, "osa.jxa", "uses JavaScript for Automation, which can reach any part of macOS")

    def bump(t: Tier, rule: str, reason: str) -> None:
        nonlocal best
        if t > best[0]:
            best = (t, rule, reason)

    # shell commands inside the script
    if js:
        for m in _JS_SHELL.finditer(script):
            bump(*_shell_tier(_unescape(m.group(2)), cwd))
        literal = len(_JS_SHELL.findall(script))
        if len(_JS_SHELL_ANY.findall(script)) > literal:
            bump(Tier.WIDE, "osa.shell_dynamic", "runs a shell command built at run time")
    else:
        for m in _AS_SHELL.finditer(script):
            bump(*_shell_tier(_unescape(m.group(1)), cwd))
            if m.group(2):
                bump(Tier.WIDE, "osa.shell_dynamic", "runs a shell command built at run time")
        if len(_AS_SHELL_ANY.findall(script)) > len(_AS_SHELL.findall(script)):
            bump(Tier.WIDE, "osa.shell_dynamic", "runs a shell command built at run time")

    modifies = False
    if js:
        m = _JS_T2.search(code)
        if m:
            modifies = True
            bump(Tier.WIDE, "osa.modify", f"changes app data or state ({short(m.group(0), 30)})")
        for rx, rule, reason in _JS_T3:
            if rx.search(code):
                bump(Tier.DANGEROUS, rule, reason)
        typing = re.search(r"\.(keystroke|keyCode)\s*\(|\.value\s*=", code)
    else:
        # the script's own variables (`set time of d0 to 0` on `set d0 to current date`) aren't app data:
        # same mask the policy uses, so the tool's tier hint agrees with the policy (D-37 live check)
        from ..safety.policy import _mask_local_sets
        masked = _mask_local_sets(code)
        m = _AS_T2_VERBS.search(masked) or _AS_SET_PROP.search(masked)
        if m:
            modifies = True
            bump(Tier.WIDE, "osa.modify", f"changes app data or state ({short(m.group(0).strip(), 30)})")
        unknown = None if m else _as_unknown_statement(code)
        if unknown:
            modifies = True
            bump(Tier.WIDE, "osa.unknown", f"runs an app command Timmy can't classify ({unknown})")
        for rx, rule, reason in _AS_T3:
            if rx.search(code if rule != "osa.admin" else script):
                bump(Tier.DANGEROUS, rule, reason)
        typing = re.search(r"\bkeystroke\b|\bkey\s+code\b|\bset\s+value\b", code, re.I)

    if typing and _PASSWORD.search(script):
        bump(Tier.DANGEROUS, "osa.password_field", "types into what looks like a password field")
    if modifies and _SETTINGS_APP.search(script):
        bump(Tier.DANGEROUS, "osa.system_settings", "changes System Settings")
    return best


# ---------------------------------------------------------------- tools

class AppleScript(Tool):
    name = "applescript"
    description = ("Run an AppleScript (or JavaScript for Automation) with osascript to read from or "
                   "control a Mac app. Returns the script's result.")
    parameters = params({
        "script": {"type": "string", "description": "the script source"},
        "language": {"type": "string", "enum": ["applescript", "javascript"], "default": "applescript"},
    }, ["script"])
    category = "os"
    timeout_s = 30
    priority = 9

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return classify_applescript(str(args.get("script", "")), str(args.get("language") or "applescript"),
                                    Path(ctx.workspace))[0]

    def plain(self, args: dict) -> str:
        script = str(args.get("script", ""))
        app = re.search(r'application\s+"([^"]+)"|Application\(\s*["\']([^"\']+)', script)
        target = f" in {app.group(1) or app.group(2)}" if app else ""
        _t, _rule, reason = classify_applescript(script, str(args.get("language") or "applescript"))
        return f"Run an {'JXA' if (args.get('language') == 'javascript') else 'AppleScript'} script{target} that {reason}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        from ..agent.focus import focus_of, needs_front
        fo = focus_of(ctx)
        script = str(args["script"])
        if fo is not None:
            if needs_front(script):
                why = await fo.before_input()
                if why:
                    return ToolResult(ok=False, output=why, data={"error": "not_in_front"})
            script = fo.script(script)
        r = await run_osascript(script, language=args.get("language") or "applescript",
                                timeout_s=self.timeout_s, cwd=Path(ctx.workspace) if Path(ctx.workspace).is_dir() else None)
        out = r["output"] or ("(no result)" if r["ok"] else "")
        if r["timed_out"]:
            out += f"\n[killed after {self.timeout_s:.0f} s timeout]"
        if not r["ok"]:
            hint = osa_hint(out)
            if hint:
                out += "\n" + hint
        return ToolResult(ok=r["ok"], output=out, untrusted=True, source="applescript",
                          data={"exit_code": r["exit_code"], "timed_out": r["timed_out"]})


class Notify(Tool):
    name = "notify"
    description = "Show a macOS notification banner to the user."
    parameters = params({
        "title": {"type": "string"},
        "text": {"type": "string"},
    }, ["title", "text"])
    category = "os"
    timeout_s = 10
    priority = 20

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED

    def plain(self, args: dict) -> str:
        return f"Show a notification \"{short(args.get('title', ''), 40)}\": {short(args.get('text', ''), 80)}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        script = f"display notification {as_str(args['text'])} with title {as_str(args['title'])}"
        r = await run_osascript(script, timeout_s=self.timeout_s)
        return ToolResult(ok=r["ok"], output="notification shown" if r["ok"] else r["output"])


class ShortcutsRun(Tool):
    name = "shortcuts_run"
    description = "Run a macOS Shortcut by name, optionally with text input. Returns its output."
    parameters = params({
        "name": {"type": "string", "description": "exact Shortcut name"},
        "input": {"type": "string", "description": "text passed to the shortcut"},
    }, ["name"])
    category = "os"
    timeout_s = 60
    priority = 24

    @staticmethod
    def allowlist(ctx: ToolContext) -> list[str]:
        return [str(x) for x in (tool_cfg(ctx.cfg).get("shortcuts_allowlist") or [])]

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.CONTAINED if str(args.get("name", "")) in self.allowlist(ctx) else Tier.WIDE

    def plain(self, args: dict) -> str:
        s = f"Run the Shortcut \"{args.get('name', '')}\""
        if args.get("input"):
            s += f" with input \"{short(args['input'], 60)}\""
        return s + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        with tempfile.TemporaryDirectory(prefix="timmy-sc-") as td:
            argv = ["/usr/bin/shortcuts", "run", args["name"]]
            if args.get("input") is not None:
                inp = Path(td) / "input.txt"
                inp.write_text(str(args["input"]), encoding="utf-8")
                argv += ["--input-path", str(inp)]
            outp = Path(td) / "output"
            argv += ["--output-path", str(outp)]
            r = await run_process(argv, cwd=Path(td), env=scrubbed_env(), timeout_s=self.timeout_s)
            result = ""
            if outp.exists():
                raw = outp.read_bytes()
                result = raw.decode("utf-8", "replace") if b"\0" not in raw[:4096] else f"(binary output, {len(raw)} bytes)"
        ok = (not r["timed_out"]) and r["exit_code"] == 0
        out = result or r["output"].strip() or ("(no output)" if ok else "shortcut failed")
        return ToolResult(ok=ok, output=out, untrusted=True, source=f"shortcut:{args['name']}",
                          data={"exit_code": r["exit_code"], "timed_out": r["timed_out"]})


__all__ = ["AppleScript", "Notify", "ShortcutsRun", "classify_applescript", "run_osascript", "as_str", "osa_hint"]

