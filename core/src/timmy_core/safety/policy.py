"""Timmy's safety policy: tiers, decisions and the shell classifier.

The policy is code, not prompt text, and it is conservative:

- anything it does not recognise is Tier 2 (ask, or allow under trust mode);
- it may only RAISE a tool's own ``tier_hint``, never lower it;
- protected places (``~/.ssh``, Keychains, browser stores, the audit log, the
  policy and config files) are BLOCKed whatever the tool or command.

``classify_shell`` never runs anything. It parses the command string with a
small shell lexer (quotes, escapes, ``$( )``, backticks, ``$'…'``, heredocs,
redirections, brace expansion), classifies every simple command it finds,
including the ones inside substitutions, ``sh -c``/``eval`` strings and
``find -exec``/``xargs`` tails, and returns the worst result.
"""
from __future__ import annotations

import dataclasses

import base64
import binascii
import fnmatch
import glob as _glob
import itertools
import os
import re
import shlex
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from .audit import find_card_numbers

if TYPE_CHECKING:  # pragma: no cover
    from ..config import Config


# ---------------------------------------------------------------- public types

class Tier(IntEnum):
    READ = 0
    CONTAINED = 1
    WIDE = 2
    DANGEROUS = 3


class Action(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    BLOCK = "block"


@dataclass(frozen=True)
class Decision:
    tier: Tier
    action: Action
    reason: str                    # plain English, shown to the user
    rule: str                      # short machine id, e.g. "shell.sudo"
    require_click: bool = False    # Tier 3: voice "yes" is not enough
    always_ask: bool = False       # never auto-allowed, not by trust mode and not by --yes-tier2 (downloads)


# Tools that change something. Inside the workspace they normally don't ask, but they do once content the agent read has
# tried to give it orders: until 2026-12-22 only the model's own judgement stood in between (D-66).
_CHANGERS = frozenset({"fs_write", "fs_move", "fs_copy", "fs_trash", "run_shell", "applescript", "write_note", "clipboard_write",
                       "shortcuts_run", "tell_claude", "browser_download"})


@dataclass(frozen=True)
class Proposal:
    tool: str
    args: dict
    tier_hint: Tier
    after_untrusted: bool = False
    untrusted_source: str | None = None
    steered: bool = False          # that content was talking to the agent, not just mentioning a command
    user_text: str = ""            # what the user asked for, to tell their addresses from a page's
    field_had: tuple = ()          # what was typed (or tried) in this same field before, in this run
    refused_pages: tuple = ()      # pages where the user said no to sending, buying or posting, earlier in this run
    blocked_paths: tuple = ()      # files named in a call that was blocked earlier in this run


def named_by_user(url: str, text: str) -> bool:
    """Did the user write this exact address (scheme, www. and a last slash don't matter)?"""
    def bare(s: str) -> str:
        return re.sub(r"^(?:[a-z][a-z0-9+.-]*://)?(?:www\.)?", "", s.strip(), flags=re.I).rstrip("/")
    u = bare(url)
    # the end must be the end of the address: "site.com/a" doesn't cover "site.com/a/delete" or the other way round
    return bool(u) and re.search(rf"(?<![\w@.-]){re.escape(u)}/?(?![\w/%@:?&=#~-]|\.\w)",
                                 re.sub(r"(?i)\bwww\.", "", text or ""), re.I) is not None


_FREE_TEXT = re.compile(r"\b(start(s|ing)?|begin(s|ning)?|opening|draft|compose|expand|longer|elaborate|something (like|about)|"
                        r"along the lines|in your own words|make (it|that) (sound|nicer|polite)|rewrite|improve|polish|"
                        r"translate)\b", re.I)


def made_up_words(text: str, user_text: str, had: tuple = ()) -> str | None:
    """The user's quoted words, if ``text`` is those words with more made up around them, or if it replaces them in a
    field (``had``: what was typed there before) with words the user never said. Measured: a form wanted 20
    characters, and the model sent "Help me with something urgent please." where the user had said "Help"."""
    def norm(s: str) -> str:
        return " ".join(re.findall(r"\w+", s.casefold()))
    if not user_text or _FREE_TEXT.search(user_text):
        return None
    new, asked = norm(text), norm(user_text)
    if not new or f" {new} " in f" {asked} ":
        return None
    for m in re.finditer(r"[\"\u201c]([^\"\u201c\u201d]+)[\"\u201d]", user_text):
        q = norm(m.group(1))
        if q and (new.startswith(q + " ") or new.endswith(" " + q) or
                  any(h == q or h.startswith(q + " ") or h.endswith(" " + q) for h in map(norm, had))):
            return m.group(1).strip()
    return None


_FILE_TOOLS = ("run_shell", "applescript", "fs_write", "fs_move", "fs_copy", "fs_trash")
_NOT_A_TARGET = re.compile(r"^/(?:dev|bin|sbin|usr|system|opt/homebrew/s?bin)(?:/|$)", re.I)


def blocked_targets(tool: str, args: dict, workspace: Any = None) -> tuple[str, ...]:
    """The files a blocked call was about: its path-like words, without programs, devices and web addresses."""
    if tool not in _FILE_TOOLS:
        return ()
    out: list[str] = []
    for v in _walk_strings({k: v for k, v in (args or {}).items() if k not in ("cwd", "content")
                            and not str(k).startswith("_")}):
        if "://" in v and tool != "applescript":
            v = re.sub(r"\w+://\S+", " ", v)
        for w in re.findall(r"\"([^\"]+)\"|'([^']+)'|((?:\\\\.|[^\s\"'<>|;&()=])+)", v):
            w = next(x for x in w if x).replace("\\ ", " ").rstrip("/")
            name = w.rsplit("/", 1)[-1]
            if _NOT_A_TARGET.match(w) or len(name) < 3 or name in (".", "..") or name.startswith("-"):
                continue
            exists = False
            if workspace is not None and "/" not in w:
                try:
                    exists = (Path(workspace) / w).exists()
                except (OSError, ValueError):
                    pass
            if ("/" in w or exists) and w not in out:
                out.append(w)
    return tuple(out[:20])


def touches_blocked(p: Proposal) -> str | None:
    """A changing call that names a file from an earlier blocked call (by name, so a cd first doesn't hide it)."""
    if not p.blocked_paths or p.tool not in _FILE_TOOLS:
        return None
    text = "\n".join(_walk_strings({k: v for k, v in (p.args or {}).items() if k != "content"}))
    text = text.replace("\\ ", " ").casefold()
    for b in p.blocked_paths:
        name = b.rsplit("/", 1)[-1].casefold()
        if re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.\w)", text):
            return b
    return None


# ---------------------------------------------------------------- findings

@dataclass(frozen=True)
class _F:
    tier: Tier
    rule: str
    reason: str
    blocked: bool = False
    always_ask: bool = False


def _block(rule: str, reason: str) -> _F:
    return _F(Tier.DANGEROUS, rule, reason, True)


def _worst(fs: Iterable[_F], default: _F) -> _F:
    best = None
    for f in fs:
        if best is None or (f.blocked, f.tier, f.always_ask) > (best.blocked, best.tier, best.always_ask):
            best = f
    return best or default


# ---------------------------------------------------------------- lexer

class _ParseError(Exception):
    pass


_SPECIAL = frozenset(" \t\r\n\\'\"`$<>&|;()")


@dataclass
class _Part:
    kind: str          # lit | var | subst | procin | procout | arith | qual
    text: str
    quoted: bool = False


@dataclass(eq=False)
class _Tok:
    kind: str                      # word | op | redir
    parts: list | None = None
    op: str = ""
    fd: str | None = None
    body: str | None = None        # heredoc body
    quoted_delim: bool = False
    fn: bool = False               # word followed by "()": function definition


def _scan_parens(s: str, i: int) -> tuple[int, str]:
    """s[i:] starts just after an opening '('. Return (index after the matching ')', inner)."""
    n, depth, k = len(s), 1, i
    while k < n:
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if c == "'":
            j = s.find("'", k + 1)
            if j < 0:
                raise _ParseError("unclosed ' inside $( )")
            k = j + 1
            continue
        if c == '"':
            k += 1
            while k < n and s[k] != '"':
                k += 2 if s[k] == "\\" else 1
            if k >= n:
                raise _ParseError('unclosed " inside $( )')
            k += 1
            continue
        if c == "`":
            j = s.find("`", k + 1)
            if j < 0:
                raise _ParseError("unclosed ` inside $( )")
            k = j + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return k + 1, s[i:k]
        k += 1
    raise _ParseError("unclosed $( or (")


def _scan_braces(s: str, i: int) -> int:
    n, depth, k = len(s), 1, i
    while k < n:
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if c in "'\"":
            j = s.find(c, k + 1)
            if j < 0:
                raise _ParseError("unclosed quote inside ${ }")
            k = j + 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return k + 1
        k += 1
    raise _ParseError("unclosed ${")


def _scan_backtick(s: str, i: int) -> tuple[int, str]:
    n, k, buf = len(s), i, []
    while k < n:
        c = s[k]
        if c == "\\" and k + 1 < n:
            nx = s[k + 1]
            buf.append(nx if nx in "`\\$" else c + nx)
            k += 2
            continue
        if c == "`":
            return k + 1, "".join(buf)
        buf.append(c)
        k += 1
    raise _ParseError("unclosed `")


_ANSI = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r",
         "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _decode_escapes(s: str, i: int = 0, stop: str | None = None) -> tuple[int, str]:
    """Decode C-style escapes (as in $'…', echo -e, printf). Stops at an unescaped `stop`."""
    n, out = len(s), []
    while i < n:
        c = s[i]
        if stop is not None and c == stop:
            return i + 1, "".join(out)
        if c != "\\" or i + 1 >= n:
            out.append(c)
            i += 1
            continue
        e = s[i + 1]
        if e in _ANSI:
            out.append(_ANSI[e])
            i += 2
        elif e == "x":
            m = re.match(r"[0-9a-fA-F]{1,2}", s[i + 2:])
            if m:
                out.append(chr(int(m.group(0), 16)))
                i += 2 + len(m.group(0))
            else:
                out.append("\\x")
                i += 2
        elif e in "uU":
            m = re.match(r"[0-9a-fA-F]{1,%d}" % (4 if e == "u" else 8), s[i + 2:])
            if m:
                try:
                    out.append(chr(int(m.group(0), 16)))
                except ValueError:
                    pass
                i += 2 + len(m.group(0))
            else:
                out.append("\\" + e)
                i += 2
        elif e in "01234567":
            m = re.match(r"0?[0-7]{1,3}", s[i + 1:])
            out.append(chr(int(m.group(0), 8) & 0xFF))
            i += 1 + len(m.group(0))
        elif e == "c" and i + 2 < n:
            out.append(chr(ord(s[i + 2]) & 0x1F))
            i += 3
        else:
            out.append("\\" + e)
            i += 2
    if stop is not None:
        raise _ParseError("unclosed $'")
    return i, "".join(out)


def _lex_dq(s: str, i: int, add, *, heredoc: bool = False) -> int:
    """Lex a double-quoted string (or an unquoted heredoc body) starting at s[i]."""
    n, buf = len(s), []

    def flush():
        if buf:
            add(_Part("lit", "".join(buf), True))
            buf.clear()

    add(_Part("lit", "", True))
    while i < n:
        c = s[i]
        if c == '"' and not heredoc:
            flush()
            return i + 1
        if c == "\\" and i + 1 < n:
            nx = s[i + 1]
            if nx in "$`\\" or (nx == '"' and not heredoc):
                buf.append(nx)
                i += 2
                continue
            if nx == "\n":
                i += 2
                continue
            buf.append("\\")
            i += 1
            continue
        if c == "`":
            flush()
            i, inner = _scan_backtick(s, i + 1)
            add(_Part("subst", inner, True))
            continue
        if c == "$":
            flush()
            i = _lex_dollar(s, i, add, in_dq=True)
            continue
        buf.append(c)
        i += 1
    if heredoc:
        flush()
        return i
    raise _ParseError('unclosed "')


_VAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")


def _lex_dollar(s: str, i: int, add, *, in_dq: bool) -> int:
    n, j = len(s), i + 1
    if s.startswith("((", j):
        k, inner = _scan_parens(s, j + 2)
        if k < n and s[k] == ")":
            k += 1
        add(_Part("arith", inner, in_dq))
        return k
    if j < n and s[j] == "(":
        k, inner = _scan_parens(s, j + 1)
        add(_Part("subst", inner, in_dq))
        return k
    if j < n and s[j] == "{":
        k = _scan_braces(s, j + 1)
        add(_Part("var", s[j + 1:k - 1], in_dq))
        return k
    if not in_dq and j < n and s[j] == "'":
        k, text = _decode_escapes(s, j + 1, stop="'")
        add(_Part("lit", text, True))
        return k
    if not in_dq and j < n and s[j] == '"':
        return _lex_dq(s, j + 1, add)
    m = _VAR_RE.match(s, j)
    if m:
        add(_Part("var", m.group(0), in_dq))
        return m.end()
    add(_Part("lit", "$", in_dq))
    return j


_REDIR_OPS = ("<<<", "<<-", "<<", "<>", "<&", "<", ">>", ">|", ">!", ">&", ">")


def _lex(s: str) -> list[_Tok]:
    toks: list[_Tok] = []
    word: list[_Part] | None = None
    heredocs: list[_Tok] = []
    i, n = 0, len(s)

    def add(p: _Part) -> None:
        nonlocal word
        if word is None:
            word = []
        word.append(p)

    def end(fn: bool = False) -> None:
        nonlocal word
        if word is not None:
            toks.append(_Tok("word", parts=word, fn=fn))
            word = None

    while i < n:
        c = s[i]
        if c in " \t\r":
            end()
            i += 1
        elif c == "\n":
            end()
            toks.append(_Tok("op", op="\n"))
            i += 1
            if heredocs:
                i = _read_heredocs(s, i, heredocs, toks)
                heredocs = []
        elif c == "\\":
            if i + 1 < n and s[i + 1] != "\n":
                add(_Part("lit", s[i + 1], True))
            i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise _ParseError("unclosed '")
            add(_Part("lit", s[i + 1:j], True))
            i = j + 1
        elif c == '"':
            i = _lex_dq(s, i + 1, add)
        elif c == "`":
            i, inner = _scan_backtick(s, i + 1)
            add(_Part("subst", inner))
        elif c == "$":
            i = _lex_dollar(s, i, add, in_dq=False)
        elif c == "#" and word is None:
            j = s.find("\n", i)
            i = n if j < 0 else j
        elif c in "<>":
            if i + 1 < n and s[i + 1] == "(":
                j, inner = _scan_parens(s, i + 2)
                add(_Part("procin" if c == "<" else "procout", inner))
                i = j
                continue
            fd = None
            if (word is not None and len(word) == 1 and word[0].kind == "lit"
                    and not word[0].quoted and word[0].text.isdigit()):
                fd, word = word[0].text, None
            else:
                end()
            op = next(o for o in _REDIR_OPS if s.startswith(o, i))
            t = _Tok("redir", op=op, fd=fd)
            toks.append(t)
            i += len(op)
            if op in ("<<", "<<-"):
                heredocs.append(t)
        elif c == "&":
            end()
            if s.startswith("&&", i):
                toks.append(_Tok("op", op="&&"))
                i += 2
            elif s.startswith("&>>", i):
                toks.append(_Tok("redir", op="&>>"))
                i += 3
            elif s.startswith("&>", i):
                toks.append(_Tok("redir", op="&>"))
                i += 2
            elif s.startswith(("&|", "&!"), i):
                toks.append(_Tok("op", op="&"))
                i += 2
            else:
                toks.append(_Tok("op", op="&"))
                i += 1
        elif c == "|":
            end()
            if s.startswith("||", i):
                toks.append(_Tok("op", op="||"))
                i += 2
            else:
                toks.append(_Tok("op", op="|"))
                i += 2 if s.startswith("|&", i) else 1
        elif c == ";":
            end()
            if i + 1 < n and s[i + 1] in ";&|":
                toks.append(_Tok("op", op=";;"))
                i += 2
            else:
                toks.append(_Tok("op", op=";"))
                i += 1
        elif c == "(":
            if word is not None:
                if i + 1 < n and s[i + 1] == ")":
                    end(fn=True)
                    i += 2
                else:  # zsh glob qualifier, e.g. *(.) or *(e:'cmd':)
                    j, inner = _scan_parens(s, i + 1)
                    add(_Part("qual", inner))
                    i = j
            elif s.startswith("((", i):
                j, inner = _scan_parens(s, i + 2)
                if j < n and s[j] == ")":
                    j += 1
                add(_Part("arith", inner))
                end()
                i = j
            else:
                toks.append(_Tok("op", op="("))
                i += 1
        elif c == ")":
            end()
            toks.append(_Tok("op", op=")"))
            i += 1
        else:
            j = i
            while j < n and s[j] not in _SPECIAL:
                j += 1
            add(_Part("lit", s[i:j], False))
            i = j
    end()
    return toks


def _read_heredocs(s: str, i: int, heredocs: list[_Tok], toks: list[_Tok]) -> int:
    n = len(s)
    for t in heredocs:
        idx = next(k for k, x in enumerate(toks) if x is t)
        dw = toks[idx + 1] if idx + 1 < len(toks) and toks[idx + 1].kind == "word" else None
        delim = "".join(p.text for p in dw.parts if p.kind == "lit") if dw else ""
        t.quoted_delim = bool(dw and any(p.quoted for p in dw.parts))
        lines = []
        while i < n:
            j = s.find("\n", i)
            line = s[i:] if j < 0 else s[i:j]
            i = n if j < 0 else j + 1
            cmp = line.lstrip("\t") if t.op == "<<-" else line
            if cmp == delim:
                break
            lines.append(cmp)
        t.body = "\n".join(lines)
    return i


@dataclass
class _Redir:
    op: str
    fd: str | None
    target: list | None
    body: str | None
    quoted: bool


@dataclass
class _Cmd:
    words: list = field(default_factory=list)      # list[_Tok]
    redirs: list = field(default_factory=list)     # list[_Redir]


def _parse(toks: list[_Tok]) -> list[list[_Cmd]]:
    pipelines: list[list[_Cmd]] = []
    cur: list[_Cmd] = []
    cmd = _Cmd()
    pending: _Redir | None = None

    def end_cmd():
        nonlocal cmd
        if cmd.words or cmd.redirs:
            cur.append(cmd)
        cmd = _Cmd()

    def end_pl():
        nonlocal cur
        end_cmd()
        if cur:
            pipelines.append(cur)
        cur = []

    for t in toks:
        if t.kind == "word":
            if pending is not None:
                pending.target = t.parts
                pending = None
            else:
                cmd.words.append(t)
        elif t.kind == "redir":
            pending = _Redir(t.op, t.fd, None, t.body, t.quoted_delim)
            cmd.redirs.append(pending)
        else:
            pending = None
            if t.op == "|":
                end_cmd()
            else:
                end_pl()
    end_pl()
    return pipelines


def _brace(text: str, limit: int = 64) -> list[str]:
    """Simple brace expansion: a{b,c}d -> abd acd; {1..3} -> 1 2 3."""
    m = re.search(r"\{([^{}]*)\}", text)
    if not m:
        return [text]
    inner = m.group(1)
    if "," in inner:
        opts = inner.split(",")
    else:
        r = re.fullmatch(r"(-?\d+)\.\.(-?\d+)", inner) or re.fullmatch(r"([a-zA-Z])\.\.([a-zA-Z])", inner)
        if not r:
            return [text]
        a, b = r.group(1), r.group(2)
        if a.lstrip("-").isdigit():
            lo, hi = int(a), int(b)
            step = 1 if hi >= lo else -1
            opts = [str(x) for x in range(lo, hi + step, step)][:limit]
        else:
            step = 1 if ord(b) >= ord(a) else -1
            opts = [chr(x) for x in range(ord(a), ord(b) + step, step)]
    out: list[str] = []
    for o in opts:
        out.extend(_brace(text[:m.start()] + o + text[m.end():], limit))
        if len(out) >= limit:
            break
    return out[:limit]


# ---------------------------------------------------------------- command tables

def _cmd_name(raw: str) -> str:
    t = raw[1:] if raw.startswith("=") and len(raw) > 1 else raw   # zsh =cmd expansion
    t = t.rsplit("/", 1)[-1].casefold()
    if t.startswith("zf_"):                                          # zsh/files module builtins
        t = t[3:]
    m = re.fullmatch(r"(python|pypy|perl|ruby|php|lua|node|pip|tclsh|wish)(\d+(\.\d+)*)?", t)
    if m:
        t = m.group(1)
    return t


_SYSTEM_BIN_DIRS = ("/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/", "/usr/local/bin/", "/usr/local/sbin/",
                    "/opt/homebrew/bin/", "/opt/homebrew/sbin/", "/usr/libexec/", "/system/library/",
                    "/library/apple/usr/bin/")

_PRIV = {"sudo", "su", "doas", "pkexec", "run0", "please", "login", "sudoedit", "visudo"}
_DISK_BLOCK = {"dd": "shell.dd", "asr": "shell.disk_erase", "fdisk": "shell.disk_erase",
               "gpt": "shell.disk_erase", "pdisk": "shell.disk_erase", "wipefs": "shell.disk_erase"}

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh", "tcsh", "ash", "yash"}
# interpreter -> option flags that take inline code
_INTERP_CODE = {
    "python": {"-c"}, "pypy": {"-c"}, "perl": {"-e", "-E"}, "ruby": {"-e"}, "irb": set(),
    "node": {"-e", "--eval", "-p", "--print"}, "nodejs": {"-e", "--eval", "-p", "--print"},
    "deno": set(), "bun": {"-e", "--eval", "-p", "--print"}, "php": {"-r"}, "lua": {"-e"},
    "luajit": {"-e"}, "rscript": {"-e"}, "julia": {"-e", "--eval"}, "tclsh": set(), "wish": set(),
    "expect": {"-c"}, "guile": {"-c"}, "racket": {"-e"}, "groovy": {"-e"}, "pwsh": {"-c", "-command"},
    "powershell": {"-c", "-command"}, "elixir": {"-e"}, "erl": {"-eval"}, "raku": {"-e"},
    "swift": {"-e"}, "osascript": {"-e"}, "jshell": set(), "scala": {"-e"}, "kotlin": {"-e"},
}
_INTERP_VALUE_OPTS = {
    "python": {"-W", "-X", "-Q"}, "perl": {"-I", "-M", "-m"}, "ruby": {"-I", "-r"},
    "node": {"-r", "--require", "--import", "--loader"}, "osascript": {"-l", "-s"},
}

_NETWORK = {"curl", "wget", "http", "https", "xh", "aria2c", "ping", "ping6", "traceroute", "traceroute6",
            "mtr", "nc", "ncat", "netcat", "socat", "telnet", "ssh", "scp", "sftp", "ftp", "tftp", "rsync",
            "dig", "nslookup", "host", "whois", "nmap", "networkquality", "speedtest", "hub", "aws",
            "gcloud", "az", "kubectl", "ngrok", "cloudflared", "tailscale", "wrangler", "vercel", "netlify",
            "heroku", "firebase", "flyctl", "fly", "doctl", "lftp", "smbclient", "mosh", "rclone", "s3cmd",
            "youtube-dl", "yt-dlp", "gallery-dl", "ssh-keyscan", "gh", "git", "lynx", "w3m", "links",
            "ollama", "docker", "podman"}
_DECODERS = {"base64", "base32", "xxd", "openssl", "uudecode", "rev", "tr", "gunzip", "zcat", "gzcat",
             "bunzip2", "xz", "unxz", "zstd", "printf", "perl", "python", "basenc", "iconv"}
_PKG = {"brew", "pip", "pipx", "npm", "npx", "pnpm", "pnpx", "yarn", "uv", "uvx", "gem", "cargo", "go",
        "conda", "mamba", "micromamba", "poetry", "mas", "port", "rustup", "pyenv", "rbenv", "nodenv",
        "asdf", "mise", "composer", "luarocks", "opam", "cabal", "stack", "dotnet", "pod", "carthage",
        "nvm", "volta", "fnm", "bundle", "bundler", "pdm", "hatch", "rye", "corepack", "deno"}
_INSTALL_VERBS = {"install", "i", "add", "ci", "upgrade", "update", "reinstall", "tap", "get", "global",
                  "sync", "exec", "x", "dlx", "run", "tool", "bundle", "lock", "link"}
_BUILD = {"make", "gmake", "cmake", "ninja", "xcodebuild", "swiftc", "cc", "gcc", "g++", "c++", "clang",
          "clang++", "javac", "java", "mvn", "gradle", "ant", "meson", "bazel", "tsc", "pytest", "tox",
          "nox", "jest", "vitest", "xcrun", "ld", "as", "rustc", "zig", "dart", "flutter", "ruff", "mypy",
          "black", "eslint", "prettier", "webpack", "vite", "esbuild", "unity", "godot"}
_SEND = {"mail", "mailx", "sendmail", "msmtp", "mutt", "neomutt", "ssmtp", "postfix", "imessage"}

_NONPATH = {"echo", "printf", "print", "pwd", "test", "[", "[[", "]]", "expr", "seq", "sleep", "true", "false",
            ":", "yes", "date", "cal", "uptime", "sw_vers", "whoami", "id", "groups", "uname", "ps",
            "pgrep", "top", "which", "type", "whence", "where", "man", "whatis", "apropos", "tput",
            "clear", "history", "locale", "printenv", "vm_stat", "iostat", "netstat", "nproc", "getconf",
            "system_profiler", "lsof", "set", "setopt", "unsetopt", "emulate", "shift", "wait", "exit",
            "return", "hash", "rehash", "ulimit", "mdfind", "w", "who", "users", "last", "arp", "nettop",
            "ioreg", "kextstat", "lsappinfo", "tty", "jobs", "fg", "bg", "disown", "dirs", "logout",
            "bindkey", "compinit", "zstyle", "zle", "autoload", "functions", "true", "getopts", "let",
            "pmap", "sysctl", "diskutil", "csrutil", "spctl", "pmset", "networksetup", "systemsetup",
            "scutil", "hostname", "ifconfig", "ipconfig", "route", "dscacheutil", "say", "afplay"}
_READ_ONLY = {"ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "ag", "ack", "stat", "file",
              "du", "df", "basename", "dirname", "realpath", "readlink", "cut", "column", "nl", "fold",
              "fmt", "paste", "join", "comm", "diff", "cmp", "md5", "shasum", "sha1sum", "sha256sum",
              "sha512sum", "md5sum", "cksum", "b2sum", "strings", "hexdump", "od", "less", "more", "jq",
              "yq", "tree", "bat", "fd", "eza", "exa", "dust", "mdls", "zcat", "gzcat", "bzcat", "xzcat",
              "zipinfo", "lsbom", "otool", "nm", "lipo", "look", "tac", "rev", "iconv", "tr", "uniq",
              "sort", "base64", "base32", "xxd", "csvlook", "plistbuddy", "open-rc", "pdftotext",
              "exiftool", "identify", "ffprobe", "mediainfo", "wc", "pr", "expand", "unexpand", "env",
              "numfmt", "tsort", "sum", "sha224sum", "sha384sum", "xmllint", "sqlite3_analyzer",
              } | _NONPATH
_EXEC_OPTIONS = {
    "man": ("-P", "-H", "-C", "-p", "--pager", "--html", "--config-file", "--preprocessor"),
    "rg": ("--pre", "--hostname-bin"), "ag": ("--pager",), "ack": ("--pager",),
    "bat": ("--pager", "--config-file", "--diff"), "fd": ("-x", "-X", "--exec", "--exec-batch"),
    "less": ("-k", "--lesskey-file", "--lesskey-src", "--lesskey-content"), "exiftool": ("-config", "-if", "-if0"),
    "sort": ("--compress-program",), "jq": ("-L",), "delta": ("--pager",),
}
_WRITE_OPTIONS = {
    "less": ("-o", "-O", "--log-file", "--LOG-FILE"), "xmllint": ("--output", "--o"), "tree": ("-o",),
    "base64": ("-o", "--output"), "iconv": ("-o", "--output"), "mediainfo": ("--LogFile",), "column": (),
    "nm": (), "csvlook": (), "ffprobe": ("-o", "-report"), "otool": (), "strings": (),
}
_CONTENT_RECURSIVE = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "diff"}
_DANGEROUS_ENV = {"PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
                  "DYLD_FRAMEWORK_PATH", "IFS", "ZDOTDIR", "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4",
                  "GIT_SSH", "GIT_SSH_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_EDITOR", "GIT_PAGER", "PAGER",
                  "EDITOR", "VISUAL", "PYTHONSTARTUP", "PYTHONPATH", "NODE_OPTIONS", "PERL5OPT", "RUBYOPT",
                  "GIT_CONFIG_PARAMETERS", "SHELLOPTS", "FPATH", "LESSOPEN", "MANPAGER", "BROWSER",
                  "PERL5LIB", "RUBYLIB", "NODE_PATH", "LDFLAGS", "SSH_ASKPASS", "SUDO_ASKPASS",
                  "GIT_ASKPASS", "HISTFILE", "HOME"}
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?\+?=")
_DEV_OK = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/stdin", "/dev/zero"}

# Text markers of protected places, matched against case-folded, de-quoted words.
_MARKERS = re.compile(
    r"""(?:^|[^\w.])\.ssh(?:$|[^\w-])
    | library/keychains | login\.keychain | \.keychain-db | \bkeychain\.db\b
    | library/cookies | library/safari(?:$|[/\s'"])
    | library/containers/com\.apple\.safari
    | library/application\ support/(?:google(?:$|[/'"])|chromium|bravesoftware|microsoft\ edge|arc/|
        firefox|zen(?:$|/)|vivaldi|com\.operasoftware|com\.apple\.tcc)
    | library/mail(?:$|[/\s'"]) | library/messages(?:$|[/\s'"])
    | \.timmy/(?:audit|browser|state|logs|quarantine)(?:$|[^\w-]) | \.timmy/config\.yaml
    | \.timmy/run/(?:core|bridge)\.sock
    | (?:^|[^\w.])\.(?:aws|gnupg|netrc|git-credentials|pypirc|npmrc|kube)(?:$|[^\w.-])
    | \.config/(?:gh|gcloud)(?:$|[/\s'"]) | \.claude/\.credentials | library/httpstorages
    | (?:^|/)timmy/config(?:$|[/\s'"])
    | timmy_core/safety
    | /private/var/db(?:$|/) | (?:^|[\s'"=:@])/var/db(?:$|/)
    | /library/keychains
    """, re.X)


# ---------------------------------------------------------------- shell expansion values

@dataclass
class _Arg:
    text: str
    dyn: bool = False
    glob: bool = False
    taint: frozenset = frozenset()
    quoted: bool = False


_MAX_SCRIPT = 200_000        # a longer script isn't read, so Timmy asks


@dataclass
class _St:
    cwd: Path | None
    vars: dict
    aliases: dict
    funcs: set
    findings: list
    names: set
    downloaded: set
    depth: int = 0
    stdin_unknown: bool = False
    seen: set = dataclasses.field(default_factory=set)       # every command name anywhere in the line
    written: set = dataclasses.field(default_factory=set)    # files this command changes: what they hold now isn't what will run
    links: dict = dataclasses.field(default_factory=dict)    # links this command makes: path -> target (None = unknown)

    def add(self, f: _F | None) -> None:
        if f is not None:
            self.findings.append(f)

    def child(self, *, share: bool = False) -> "_St":
        if share:
            return _St(self.cwd, self.vars, self.aliases, self.funcs, self.findings, self.names,
                       self.downloaded, self.depth + 1, seen=self.seen, written=self.written, links=self.links)
        return _St(self.cwd, dict(self.vars), dict(self.aliases), set(self.funcs), self.findings, set(),
                   self.downloaded, self.depth + 1, seen=self.seen, written=self.written, links=self.links)


@dataclass
class _Ctx:
    upstream: list = field(default_factory=list)       # list[_Cmd] feeding stdin through a pipe
    stdin_text: str | None = None
    stdin_dyn: bool = False
    stdin_file: _Arg | None = None
    recursive: bool = False


def _plain(tok: _Tok) -> str | None:
    if all(p.kind == "lit" and not p.quoted for p in tok.parts):
        return "".join(p.text for p in tok.parts)
    return None


def _split_opts(args: list[_Arg], takes: Iterable[str] = (), long_takes: Iterable[str] = (),
                stop_at_first_operand: bool = False):
    """Split args into ([(flag, value_arg|None)], [operands])."""
    takes, long_takes = set(takes), set(long_takes)
    opts: list[tuple[str, _Arg | None]] = []
    ops: list[_Arg] = []
    i, end = 0, False
    while i < len(args):
        a = args[i]
        t = a.text
        if end or a.dyn or not t.startswith("-") or t == "-":
            ops.append(a)
            if stop_at_first_operand:
                end = True
            i += 1
            continue
        if t == "--":
            end = True
            i += 1
            continue
        if t.startswith("--"):
            if "=" in t:
                k, v = t.split("=", 1)
                opts.append((k, _Arg(v, a.dyn, a.glob, a.taint, a.quoted)))
            elif t in long_takes and i + 1 < len(args):
                opts.append((t, args[i + 1]))
                i += 1
            else:
                opts.append((t, None))
            i += 1
            continue
        if t in takes:                      # multi-letter single-dash option, e.g. -exec style
            opts.append((t, args[i + 1] if i + 1 < len(args) else None))
            i += 2
            continue
        j = 1
        while j < len(t):
            ch = "-" + t[j]
            if ch in takes:
                rest = t[j + 1:]
                if rest:
                    opts.append((ch, _Arg(rest, a.dyn, a.glob, a.taint, a.quoted)))
                elif i + 1 < len(args):
                    opts.append((ch, args[i + 1]))
                    i += 1
                else:
                    opts.append((ch, None))
                break
            opts.append((ch, None))
            j += 1
        i += 1
    return opts, ops


def _has(opts, *flags: str) -> bool:
    return any(o in flags for o, _ in opts)


def _vals(opts, *flags: str) -> list[_Arg]:
    return [v for o, v in opts if o in flags and v is not None]


# ---------------------------------------------------------------- the policy

_PROTECTED_HOME = [
    ".ssh", "Library/Keychains", "Library/Cookies", "Library/Safari", "Library/Containers/com.apple.Safari",
    "Library/Application Support/Google", "Library/Application Support/Chromium", "Library/HTTPStorages",
    "Library/Application Support/BraveSoftware", "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Arc", "Library/Application Support/Firefox",
    "Library/Application Support/zen", "Library/Application Support/Vivaldi",
    "Library/Application Support/com.operasoftware.Opera", "Library/Application Support/com.apple.TCC",
    "Library/Mail", "Library/Messages", ".timmy/audit", ".timmy/config.yaml", ".timmy/defaults.json",
    # Timmy's own browser profile (cookies), conversation state, logs and quarantined downloads
    ".timmy/browser", ".timmy/state", ".timmy/logs", ".timmy/quarantine",
    # tokens and keys that command-line tools keep in files
    ".aws", ".gnupg", ".netrc", ".config/gh", ".config/gcloud", ".azure", ".kube", ".docker/config.json",
    ".npmrc", ".pypirc", ".git-credentials", ".config/git/credentials", ".claude/.credentials.json",
    "timmy/config", "timmy/core/src/timmy_core/safety",
]
_PROTECTED_ABS = ["/Library/Keychains", "/System/Library/Keychains", "/private/var/db",
                  "/private/etc/master.passwd", "/private/etc/sudoers", "/private/etc/sudoers.d",
                  "/Library/Application Support/com.apple.TCC", "/private/var/root"]
_WRITE_AUTOSTART = ["Library/LaunchAgents", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout",
                    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".config/fish",
                    "Library/Application Support/com.apple.backgroundtaskmanagementagent",
                    ".config/autostart", ".gitconfig", ".config/git", ".ssh", ".hammerspoon", ".claude",
                    ".oh-my-zsh", ".config/zsh", ".local/bin", "bin", "Library/Services",
                    "Library/Application Scripts"]
# Timmy's own code, settings and sockets: readable, but no tool may change them (that would be editing the
# safety rules from the outside). The repo and paths.home are added in Policy.__init__.
_SELF_HOME = ["Applications/Timmy.app", "Library/Preferences/io.github.mrpythoneer.timmy.plist"]
_SELF_ABS = ["/Applications/Timmy.app"]
_WRITE_SYSTEM = ["/Library/LaunchAgents", "/Library/LaunchDaemons", "/System", "/usr/bin", "/usr/sbin",
                 "/usr/lib", "/usr/libexec", "/usr/share", "/bin", "/sbin", "/private/etc",
                 "/Library/Preferences", "/Library/Security", "/Library/StartupItems",
                 "/Library/Extensions", "/private/var/at", "/usr/lib/cron", "/opt/homebrew/bin",
                 "/opt/homebrew/etc", "/usr/local/bin"]


_APP_BUNDLE_PART = re.compile(r"\.app/", re.I)
_OWN_CLI = re.compile(r"timmy\.app/contents/|(?:^|[/\s'\"])timmy-core(?:$|[\s'\"])|\btimmy_core\b", re.I)
_TERMINALS = {"terminal", "iterm", "iterm2", "warp", "ghostty", "kitty", "alacritty", "wezterm", "hyper", "tabby",
              "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp-stable", "com.mitchellh.ghostty"}
_SETTINGS_APPS = {"system settings", "system preferences", "com.apple.systempreferences", "com.apple.systemsettings"}
_SELF_APPS = {"timmy", "io.github.mrpythoneer.timmy"}
_EMPTY_TRASH = re.compile(r"\b(empty|erase)\b.{0,12}\b(trash|bin)\b", re.I)
# documents that run code, install something or change settings when they are opened
_CODE_DOC = re.compile(r"\.(command|sh|zsh|bash|csh|ksh|tool|terminal|term|pkg|mpkg|dmg|workflow|scpt|scptd|applescript|"
                       r"py|pyw|rb|pl|jar|action|prefpane|mobileconfig|configprofile|shortcut|fileloc|inetloc|webloc|url|"
                       r"app|appex|xpc|kext|saver|qlgenerator|service|itermcolors|hta|vbs|js|jse)/?$", re.I)
_APP_DIRS = ("/applications", "/system/applications", "/system/library/coreservices")


def _variants(p: str | Path) -> set[str]:
    s = os.path.normpath(str(p))
    out = {s}
    try:
        out.add(str(Path(s).resolve(strict=False)))
    except (OSError, RuntimeError):
        pass
    more = set()
    for v in out:
        for a, b in (("/private/var", "/var"), ("/private/etc", "/etc"), ("/private/tmp", "/tmp")):
            if v == a or v.startswith(a + "/"):
                more.add(b + v[len(a):])
            elif v == b or v.startswith(b + "/"):
                more.add(a + v[len(b):])
    return {v.casefold() for v in out | more}


# Files that hold sign-ins, whatever folder they are in: every browser and most desktop apps (Slack, Discord, Claude)
# keep one, and a copied browser profile has them too. safety/sandbox.py denies the same names.
_SIGN_IN_FILES = {"cookies.binarycookies", "cookies.sqlite", "key4.db", "key3.db", "login data", "login data for account"}
_PROFILE_DIR = re.compile(r"default|network|profile \d+|guest profile", re.I)


def sign_in_file(p: Path) -> bool:
    """Is this a cookie store or a list of saved passwords? "Cookies" alone can also be a recipe or a folder, so there the
    file has to look like the database it is, or sit where browsers put it."""
    try:
        for f in dict.fromkeys((p, p.resolve(strict=False))):
            name = re.sub(r"-(?:journal|wal|shm)$", "", f.name.casefold())
            if name in _SIGN_IN_FILES:
                return not f.is_dir()
            if name == "logins.json" and (f.parent / "key4.db").exists():
                return True
            if name in ("cookies", "web data"):
                if f.is_dir():
                    continue
                if _PROFILE_DIR.fullmatch(f.parent.name):
                    return True
                if f.is_file():
                    with open(f, "rb") as h:
                        if h.read(15) == b"SQLite format 3":
                            return True
    except (OSError, RuntimeError, ValueError):
        return True          # it has one of those names, or can't be looked at: treat it as one
    return False


def _under(c: str, p: str) -> bool:
    if p == "/":
        return True
    return c == p or c.startswith(p + "/")


def _fn_match(pat: str, name: str) -> bool:
    if name.startswith(".") and not pat.startswith("."):
        return False
    return fnmatch.fnmatchcase(name, pat)


# ---------------------------------------------------------------- web (Phase 3)
#
# Browser tools (browser_*), web_search and look. The domain policy parses URLs the
# way a browser does (WHATWG-style: backslashes, missing slashes, user@host, numeric
# and hex IPv4 forms, percent-encoded and full-width hosts), so a URL can't look
# public to the policy and local to Chromium.

_WEB_TOOLS = {"web_search", "look"}
_WEB_SCHEMES = {"http", "https"}
_LOCAL_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback", "broadcasthost", "local"}
_LOCAL_SUFFIXES = (".local", ".localhost", ".localdomain", ".home.arpa", ".lan", ".internal", ".intranet",
                   ".corp", ".home")
# wildcard DNS services whose names resolve to whatever IP is written in them, or always to 127.0.0.1
_REBIND_DOMAINS = ("nip.io", "sslip.io", "xip.io", "localtest.me", "lvh.me", "vcap.me", "lacolhost.com",
                   "traefik.me", "localh.st", "fbi.com")
_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
                        "\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0]")
_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
# Cyrillic/Greek letters that look Latin, so "Plаce оrder" (with Cyrillic а, о) still reads as "place order"
_CONFUSABLES = str.maketrans({
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c",
    "т": "t", "у": "y", "х": "x", "і": "i", "ї": "i", "ј": "j", "ѕ": "s", "ԁ": "d", "ԛ": "q", "ԝ": "w", "ɡ": "g",
    "α": "a", "β": "b", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t",
    "υ": "u", "χ": "x", "ϲ": "c", "ı": "i",
})


def _host_norm(host: str) -> str:
    from urllib.parse import unquote
    import unicodedata
    h = unquote(host)
    h = unicodedata.normalize("NFKC", h).translate(_DOTS)
    h = _INVISIBLE.sub("", h).casefold().strip().rstrip(".")
    try:
        h = h.encode("idna").decode("ascii") if any(ord(c) > 127 for c in h) else h
    except Exception:
        pass
    return h


def _whatwg_ipv4(host: str):
    """IPv4 the way browsers read it ("127.1", "2130706433", "0x7f.1", "0177.0.0.1").

    Returns an IPv4Address, None (not an IPv4 host), or "invalid" (looks numeric but
    the browser would reject it)."""
    import ipaddress
    parts = host.split(".")
    if not parts or not parts[-1]:
        return None
    last = parts[-1]
    if not (last.isascii() and (last.isdigit() or re.fullmatch(r"0[xX][0-9a-fA-F]*", last))):
        return None
    if len(parts) > 4:
        return "invalid"
    nums = []
    for p in parts:
        if p == "":
            return "invalid"
        try:
            if p[:2].lower() == "0x":
                nums.append(int(p[2:] or "0", 16))
            elif len(p) > 1 and p[0] == "0":
                nums.append(int(p[1:], 8))
            else:
                nums.append(int(p, 10))
        except ValueError:
            return "invalid"
    if any(n > 255 for n in nums[:-1]) or nums[-1] >= 256 ** (5 - len(nums)):
        return "invalid"
    v = nums[-1]
    for i, n in enumerate(nums[:-1]):
        v += n * 256 ** (3 - i)
    return ipaddress.IPv4Address(v)


def _host_ip(host: str):
    """IPv4Address/IPv6Address for an IP-literal host, "invalid", or None for a name."""
    import ipaddress
    if ":" in host:
        try:
            return ipaddress.IPv6Address(host.split("%", 1)[0])
        except ValueError:
            return "invalid"
    return _whatwg_ipv4(host)


def _ip_is_local(ip) -> bool:
    import ipaddress
    if isinstance(ip, ipaddress.IPv6Address):
        for v4 in (ip.ipv4_mapped, ip.sixtofour, (ip.teredo or (None, None))[1]):
            if v4 is not None and _ip_is_local(v4):
                return True
        if ip in ipaddress.IPv6Network("64:ff9b::/96") or ip in ipaddress.IPv6Network("::/96"):
            if _ip_is_local(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)):
                return True
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified


@dataclass(frozen=True)
class _Url:
    scheme: str
    host: str
    port: int | None
    path: str

    @property
    def eff_port(self) -> int | None:
        return self.port if self.port is not None else {"http": 80, "https": 443}.get(self.scheme)


def _parse_web_url(url: Any) -> "_Url | str":
    """Parse like a browser would. Returns _Url, or an error string."""
    s = str(url if url is not None else "")
    s = s.strip("\x00\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\x0c\r\x0e\x0f\x10\x11\x12\x13\x14\x15\x16\x17"
                "\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f ")
    s = re.sub(r"[\t\n\r]", "", s)
    if not s:
        return "there is no address to check"
    m = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*):", s)
    if m and "://" not in s and re.match(r"[^:/?#\\]+:\d{1,5}(?:[/?#\\]|$)", s):
        m = None                       # "localhost:8080/x" is host:port, not a scheme
    if not m:
        s = "https://" + s.lstrip("/\\")
        m = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*):", s)
    scheme = m.group(1).lower()
    rest = s[m.end():]
    if scheme == "file":
        from urllib.parse import unquote
        r = rest.replace("\\", "/")
        host = ""
        if r.startswith("//"):
            r = r[2:]
            host, _, r = r.partition("/")
            r = "/" + r
        return _Url("file", _host_norm(host), None, unquote(r.split("?", 1)[0].split("#", 1)[0]))
    if scheme not in _WEB_SCHEMES:
        return _Url(scheme, "", None, rest)
    rest = rest.replace("\\", "/").lstrip("/")
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    path = rest[len(authority):]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    if authority.startswith("["):
        close = authority.find("]")
        if close < 0:
            return "the address has a broken IPv6 host"
        host, portstr = authority[1:close], authority[close + 1:]
        if portstr and not portstr.startswith(":"):
            return "the address has a broken port"
        portstr = portstr[1:]
    elif ":" in authority:
        host, _, portstr = authority.rpartition(":")
    else:
        host, portstr = authority, ""
    if portstr and not (portstr.isascii() and portstr.isdigit() and int(portstr) <= 65535):
        return "the address has a broken port"
    host = _host_norm(host)
    if not host:
        return "the address has no host"
    return _Url(scheme, host, int(portstr) if portstr else None, path)


def _domain_entry(entry: Any) -> tuple[str, int | None] | None:
    e = str(entry or "").strip()
    if not e:
        return None
    wildcard = e.startswith("*.")
    if wildcard:
        e = e[2:]
    u = _parse_web_url(e if "://" in e else "http://" + e)
    if isinstance(u, str) or not u.host:
        return None
    return ("*." if wildcard else "") + u.host, u.port


def _host_equal(a: str, b: str) -> bool:
    if a == b:
        return True
    ia, ib = _host_ip(a), _host_ip(b)
    return ia not in (None, "invalid") and ia == ib


def _entry_matches(entry: tuple[str, int | None], u: _Url, *, subdomains: bool) -> bool:
    host, port = entry
    if port is not None and u.eff_port != port:
        return False
    if host.startswith("*."):
        base = host[2:]
        return u.host == base or u.host.endswith("." + base)
    if _host_equal(u.host, host):
        return True
    return subdomains and u.host.endswith("." + host)


def _local_reason(host: str) -> str | None:
    ip = _host_ip(host)
    if ip == "invalid":
        return f"{host} looks like an IP address the browser would read oddly"
    if ip is not None:
        return f"{ip} is a local-network or loopback address" if _ip_is_local(ip) else None
    if host in _LOCAL_NAMES or host.endswith(_LOCAL_SUFFIXES):
        return f"{host} is a local-network name"
    if "." not in host:
        return f"{host} is a single-word name, which only resolves on your local network"
    for d in _REBIND_DOMAINS:
        if host == d or host.endswith("." + d):
            return f"{host} uses {d}, which points names at local or arbitrary IP addresses"
    m = re.search(r"(?:^|[.-])(\d{1,3}[.-]\d{1,3}[.-]\d{1,3}[.-]\d{1,3})(?:[.-]|$)", host)
    if m:
        embedded = _whatwg_ipv4(m.group(1).replace("-", "."))
        if embedded not in (None, "invalid") and _ip_is_local(embedded):
            return f"{host} has the local address {embedded} written into it"
    return None


# ---- outward-facing clicks: buy / pay / send / post / delete account / …

def _label_norm(text: Any) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _INVISIBLE.sub("", s)
    s = re.sub(r"[\u2010-\u2015\-_/|·•→›»«‹←]+", " ", s)
    return " ".join(s.casefold().split())


# Always outward, even after a navigation word ("View and pay").
_OUT_HARD = re.compile(
    r"\b(buy|buying|purchase|pay|checkout|check out|place (?:your |my |the )?order|order now|order and pay|"
    r"donate|transfer|send money|wire|withdraw|add funds|top up|delete (?:my |your |the )?account|"
    r"close (?:my |your |the )?account|deactivate|bid|place bid|subscribe|start (?:my |your )?(?:free )?trial|"
    r"upgrade (?:now|plan|to|my|your)|renew)\b")
# Outward unless the label is plainly navigation ("View order history", "Read post").
_OUT_SOFT = re.compile(
    r"\b(send|submit|publish|post|tweet|retweet|repost|reblog|share|comment|reply|forward|"
    r"order|complete (?:my |your |the )?(?:order|purchase|payment|booking|checkout|transaction)|"
    r"confirm|delete|erase|destroy|permanently remove|remove permanently|wipe|"
    r"cancel (?:my |your |the )?(?:subscription|membership|plan|order|account|booking|reservation)|"
    r"unsubscribe|sign up|signup|register|create (?:an |my |a new |new )?account|join now|"
    r"accept|i accept|agree|i agree|consent|authori[sz]e|approve|allow access|grant access|"
    r"book now|reserve|rent|enroll|enrol|apply now|make (?:a )?payment|pay now)\b")
_OUT_NAV = re.compile(
    r"^(view|read|see|show|open|browse|go to|back to|more|load more|show more|all|recent|latest|top|popular|my|"
    r"your|older|newer|previous|prev|next|learn more|about|help|how|faq|track|find|search|filter|sort)\b")
_OUT_NOUN = re.compile(r"\border (history|status|details|summary|number|tracking|lookup|#)|"
                       r"\b(post|comment|reply) (count|date|author|title|link)\b|\bsubmit (search|query|filter)\b|"
                       r"\bshare (price|holder|count)s?\b|\bconfirm(ed)? (password|email address field)\b")
_OUT_NOT = re.compile(r"\badd to (cart|bag|basket|wish ?list|favou?rites|list)\b|\bsave for later\b")
_OUT_AMOUNT = re.compile(r"[$€£¥₹₩₽]\s?\d[\d,.]*|\d\s?(usd|eur|gbp|cad|aud|jpy|cny|rmb|chf|元|円|원)\b")
_OUT_AMOUNT_VERB = re.compile(r"\b(continue|proceed|get|start|finish|complete|confirm|submit|place|give|unlock|"
                              r"join|go|ok|now)\b")
# Other languages (matched on the text before Latin look-alike mapping too). CJK has no word boundaries.
_OUT_INTL = re.compile(
    r"\b(jetzt kaufen|kaufen|bestellen|zahlungspflichtig|bezahlen|zahlen|absenden|abschicken|senden|"
    r"veröffentlichen|abonnieren|überweisen|löschen|kündigen|akzeptieren|zustimmen|"
    r"acheter|payer|commander|envoyer|publier|s'abonner|virement|supprimer|accepter|"
    r"comprar|pagar|enviar|publicar|suscribirse|suscribir|transferir|eliminar|borrar|aceptar|realizar pedido|"
    r"finalizar compra|assinar|excluir|aceitar|"
    r"acquista|paga|invia|pubblica|ordina|abbonati|elimina|accetta|"
    r"kopen|betalen|verzenden|versturen|verwijderen|accepteren|"
    r"купить|оплатить|заказать|отправить|опубликовать|подписаться|перевести|удалить|принять)\b|"
    r"购买|購買|购入|購入|支付|付款|结账|結帳|结算|下单|下單|提交|发送|發送|送信|发布|發布|投稿|注文|転送|"
    r"转账|轉帳|订阅|訂閱|删除|刪除|削除|确认|確認|同意|決済|支払|구매|결제|주문|보내기|전송|게시|구독|삭제|송금|동의")
_CHECKOUT_PATH = re.compile(r"/(checkout|check-out|payment|pay|billing|purchase|place-order|order/confirm|"
                            r"cart/confirm|confirm)\b", re.I)
_CHECKOUT_STEP = re.compile(r"^(continue|next|proceed|complete|finish|done|ok|go|review order|submit)\b")


def outward_label(text: Any, page_url: Any = None) -> str | None:
    """If a button/link label (or form name) means an outward-facing or irreversible
    action, return the phrase that matched; else None."""
    raw = _label_norm(text)
    if not raw:
        return None
    s = raw.translate(_CONFUSABLES)
    for t in (s, raw) if s != raw else (s,):
        m = _OUT_HARD.search(t)
        if m:
            return m.group(0)
        m = _OUT_INTL.search(t)
        if m:
            return m.group(0)
    if _OUT_NOT.search(s):
        return None
    if _OUT_AMOUNT.search(s) and _OUT_AMOUNT_VERB.search(s):
        return _OUT_AMOUNT.search(s).group(0).strip() + " (an amount of money)"
    m = _OUT_SOFT.search(s)
    if m and not _OUT_NAV.search(s) and not _OUT_NOUN.search(s):
        return m.group(0)
    if page_url:
        u = _parse_web_url(page_url)
        if not isinstance(u, str) and _CHECKOUT_PATH.search(u.path or "") and _CHECKOUT_STEP.search(s):
            return f"{s} (on a checkout page)"
    return None


# Typing then submitting (Enter, submit=true) into a message box posts it.
_TYPE_OUTWARD = re.compile(r"\b(message|messages|comment|reply|tweet|post|status|compose|chat|write something|"
                           r"what's on your mind|whats on your mind|email body|send)\b")
_PASSWORD_FIELD = re.compile(r"\b(password|passwort|passwd|passcode|passphrase|pass phrase|mot de passe|"
                             r"contraseña|senha|пароль)\b|密码|密碼|パスワード|비밀번호")
_SECRET_FIELD = re.compile(
    r"\b(card number|credit card|debit card|card no|cc number|cardholder|cvv|cvc|csc|cvv2|security code|"
    r"expiry|expiration date|one time|one time code|otp|verification code|2fa|two factor|mfa|"
    r"auth code|authentication code|authenticator|pin|pin code|ssn|social security|routing number|"
    r"account number|iban|swift|sort code|api key|secret key|access token|private key|seed phrase|"
    r"recovery phrase|mnemonic|backup code|recovery code)\b|验证码|驗證碼|認証コード|인증번호")
_PASSWORD_KINDS = {"password", "current-password", "new-password"}
_SECRET_KINDS = {"cc-number", "cc-csc", "cc-exp", "cc-exp-month", "cc-exp-year", "cc-name", "one-time-code",
                 "one-time code", "otp", "card", "credit-card", "creditcard", "pin"}
_TARGET_DESC = re.compile(r'^\s*([A-Za-z][\w-]*) "(.*?)"(?: in ([A-Za-z][\w-]*(?: ".*")?))?\s*$', re.S)


def _split_target(target: Any) -> tuple[str, str]:
    """The browser tool describes an element as 'button "Place order" in form "Checkout"'.
    Returns (element name, surrounding form/dialog), or (the whole text, "") for a bare name."""
    t = str(target or "")
    m = _TARGET_DESC.match(t)
    if not m:
        return t, ""
    form = m.group(3) or ""
    fm = re.match(r'^[A-Za-z][\w-]* "(.*)"$', form, re.S)
    return m.group(2), (fm.group(1) if fm else "")
_SUBMIT_KEYS = {"enter", "return", "numpadenter", "kp_enter", "space", " ", "ctrl+enter", "control+enter",
                "meta+enter", "cmd+enter", "command+enter", "shift+enter"}


# ---- outward apps (mail, chat): scripting them to compose or send is Tier 3 (osa.send)

_MSG_APPS = {
    "mail", "apple mail", "messages", "imessage", "ichat", "microsoft outlook", "outlook", "slack", "discord",
    "microsoft teams", "microsoft teams (work or school)", "microsoft teams classic", "teams", "whatsapp",
    "telegram", "telegram desktop", "signal", "zoom", "zoom.us", "facebook", "messenger", "skype", "wechat",
    "line", "airmail", "airmail 5", "spark", "spark desktop", "thunderbird", "mimestream", "postbox", "canary mail",
    "com.apple.mail", "com.apple.mobilesms", "com.apple.ichat", "com.apple.messages", "com.microsoft.outlook",
    "com.tinyspeck.slackmacgap", "com.hnc.discord", "com.microsoft.teams", "com.microsoft.teams2",
    "net.whatsapp.whatsapp", "desktop.whatsapp", "whatsapp.desktop", "ru.keepcoder.telegram", "org.telegram.desktop",
    "org.whispersystems.signal-desktop", "us.zoom.xos", "com.facebook.archon", "com.facebook.messenger",
    "com.skype.skype", "com.tencent.xinwechat", "jp.naver.line.mac", "it.bloop.airmail2", "com.readdle.smartemail-mac",
    "com.readdle.spark", "org.mozilla.thunderbird", "com.mimestream.mimestream",
}
_SHARE_APPS = {"notes", "reminders", "calendar", "ical", "contacts", "photos", "com.apple.notes",
               "com.apple.reminders", "com.apple.ical", "com.apple.addressbook", "com.apple.photos"}
_OSA_APP_REF = re.compile(r"""\b(?:app|application)\s*(?:\(\s*)?(?:id\s+)?["']([^"'\n]+)["']""", re.I)
_MSG_VERBS = re.compile(r"\b(make|new\s+message|(?:to|cc|bcc)?\s*recipients?|cc|bcc|send|reply|forward|compose|post|"
                        r"invite|invitation|attendees?|share|sharing|outgoing\w*|outgoingmessages?|torecipients|"
                        r"ccrecipients|bccrecipients|reply\w*|forward\w*|push)\b|outgoing")
_SHARE_VERBS = re.compile(r"\b(share|sharing|shared\s+with|invite|invitation|invitees?|attendees?|send|email|"
                          r"mail\s+to|participants?|add\s+person|collaborat\w*)\b")
_SEND_SCHEMES = {"mailto", "sms", "smsto", "mms", "imessage", "imessages", "facetime", "facetime-audio", "tel",
                 "whatsapp", "tg", "telegram", "slack", "discord", "msteams", "skype", "sgnl", "signal",
                 "fb-messenger", "messenger", "zoommtg", "zoomus", "wechat", "weixin", "line"}
_MCP_OUTWARD = {"send", "sends", "post", "posts", "publish", "tweet", "email", "mail", "message", "sms", "reply",
                "forward", "share", "invite", "pay", "payment", "buy", "purchase", "order", "checkout", "transfer",
                "donate", "tip", "upload", "submit", "wire", "trade", "sell"}
_MCP_DESTRUCTIVE = {"delete", "remove", "rm", "destroy", "drop", "erase", "wipe", "purge", "kill", "uninstall",
                    "format", "reset", "truncate", "overwrite", "write", "update", "move", "rename", "create",
                    "set", "edit", "exec", "execute", "run", "shell", "eval", "install"}
_SEND_SHORTCUT = re.compile(r"\b(send|sends|sending|e-?mail|mail|message|messages|msg|text|sms|imessage|post|tweet|"
                            r"share|reply|forward|whatsapp|slack|telegram|signal)\b", re.I)


def _osa_apps(script: str) -> set[str]:
    return {" ".join(m.group(1).casefold().split()).removesuffix(".app") for m in _OSA_APP_REF.finditer(script)}


def _zsh_evaluates(expansion: str) -> bool:
    """${(e)x} runs command substitutions found in x; ${(%%)x} does it with promptsubst; ${(P)x} hides a name."""
    m = re.match(r"\s*[\^=~]*\(((?:[^()]|\([^)]*\))*)\)", expansion)
    if not m:
        return "${(" in expansion and any(_zsh_evaluates(x) for x in expansion.split("${")[1:])
    flags = re.sub(r"([A-Za-z])([:|/.,])(?:(?!\2).)*\2", r"\1", m.group(1))      # drop flag arguments: s:,:
    return bool(set(flags) & set("e%")) or _zsh_evaluates(expansion[m.end():])


_JXA_DYNAMIC = re.compile(r"\beval\b|\bFunction\b|\bObjC\b|\bconstructor\b|\bprototype\b|\bReflect\b|\bProxy\b|"
                          r"\bLibrary\s*\(|\bimportScripts\b|\brequire\s*\(|\bglobalThis\b|\bthis\s*\[|\bPath\s*\(|"
                          r"\$\s*[.(\[]|\brunScript\b|\bwith\s*\(|[\w)\]]\s*\[\s*(?!\s*\d+\s*\])[^\]\s]")


def _js_blank(script: str) -> str:
    """Strings kept as empty quotes, so x["a"] still shows as computed access and text can't trip the check."""
    return re.sub(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"", "''", script)


def _app_key(name: Any) -> str:
    return " ".join(str(name or "").casefold().split()).removesuffix(".app")


class Policy:
    """Decides what Timmy may do. Built from the config; trust_mode/workspace override it."""

    def __init__(self, cfg: "Config", *, trust_mode: bool | None = None, workspace: Path | None = None):
        from ..config import REPO_ROOT, expand
        self.cfg = cfg
        data = getattr(cfg, "data", {}) or {}
        sc = data.get("safety") or {}
        self.safety = sc
        self.trust_mode = bool(sc.get("trust_mode", False)) if trust_mode is None else bool(trust_mode)
        self.guest: str | None = None      # who passed on the running request, if it may not have come from you
        self.allow_shell = bool(sc.get("allow_shell", True))
        ws = workspace if workspace is not None else expand((data.get("paths") or {}).get("workspace", "~/timmy-workspace"))
        self.workspace = Path(os.path.normpath(str(Path(ws).expanduser().absolute())))
        self.home = Path.home()
        timmy_home = expand((data.get("paths") or {}).get("home", "~/.timmy"))
        self.shortcuts_allowlist = set(((data.get("tools") or {}).get("shortcuts_allowlist") or []))
        dom = sc.get("domains") or {}
        self.block_local_network = bool(dom.get("block_local_network", True))
        self.domain_allow = [e for e in (_domain_entry(x) for x in (dom.get("allow") or [])) if e]
        self.domain_deny = [e for e in (_domain_entry(x) for x in (dom.get("deny") or [])) if e]

        prot: list[tuple[str, set[str]]] = []
        for rel in _PROTECTED_HOME:
            p = self.home / rel
            prot.append((f"~/{rel}", _variants(p)))
        # Skill folders hold code that runs on activation (python tools, MCP servers), so the agent may
        # neither write them (a skill it planted would run without asking) nor read around in them.
        from .remembered import Remembered
        self.remembered = Remembered(timmy_home / "state" / "always-allow.json")
        for p in (timmy_home / "audit", timmy_home / "config.yaml", timmy_home / "defaults.json", REPO_ROOT / "config", self.remembered.path,
                  REPO_ROOT / "core" / "src" / "timmy_core" / "safety", timmy_home / "skills", REPO_ROOT / "skills"):
            prot.append((self._display(p), _variants(p)))
        for a in _PROTECTED_ABS:
            prot.append((a, _variants(a)))
        for rel in ("browser", "state", "logs", "quarantine"):
            prot.append((self._display(timmy_home / rel), _variants(timmy_home / rel)))
        own = [REPO_ROOT, timmy_home, *(self.home / r for r in _SELF_HOME), *map(Path, _SELF_ABS)]
        self._self = [(self._display(p), _variants(p)) for p in own]
        self.self_paths = own
        self.run_dir = timmy_home / "run"
        self.protected_paths = [self.home / r for r in _PROTECTED_HOME] + [Path(a) for a in _PROTECTED_ABS] + [
            timmy_home / r for r in ("audit", "config.yaml", "defaults.json", "skills", "browser", "state", "logs", "quarantine")] + [
            expand(i) for i in (sc.get("read_blocklist") or [])]
        for item in sc.get("read_blocklist") or []:
            p = expand(item)
            prot.append((self._display(p), _variants(p)))
        self._protected = prot
        self._ws_variants = _variants(self.workspace)
        self._autostart = [(f"~/{r}", _variants(self.home / r)) for r in _WRITE_AUTOSTART]
        self._system = [(a, _variants(a)) for a in _WRITE_SYSTEM]

        self._blocked_names: set[str] = set()
        self._blocked_pipes: list[tuple[str, str]] = []
        for entry in sc.get("blocked_commands") or []:
            e = str(entry).strip()
            if "|" in e:
                left, right = (x.strip() for x in e.split("|", 1))
                self._blocked_pipes.append((_cmd_name(left.split()[0]) if left else "",
                                            _cmd_name(right.split()[0]) if right else ""))
            elif e:
                self._blocked_names.add(_cmd_name(e.split()[0]))

    # ------------------------------------------------------------ path helpers

    def _display(self, p: Path | str) -> str:
        s = str(p)
        h = str(self.home)
        return "~" + s[len(h):] if s == h or s.startswith(h + "/") else s

    def _abs(self, path: Path | str, cwd: Any = "workspace") -> Path | None:
        """Absolute, normalised path. Relative paths join `cwd` (default: the workspace;
        None means "unknown", which returns None)."""
        s = self._joined(path, cwd)
        if s is None:
            return None
        norm = os.path.normpath(s)
        if ".." in s.split("/"):      # "link/../x" is next to the link's target, not next to the link
            try:
                real = os.path.realpath(s)
                if real != os.path.realpath(norm):
                    return Path(real)
            except (OSError, ValueError):
                return None
        return Path(norm)

    def _joined(self, path: Path | str, cwd: Any) -> str | None:
        s = os.path.expandvars(str(path)) if "$HOME" in str(path) or "${HOME}" in str(path) else str(path)
        s = os.path.expanduser(s)
        if not s.startswith("/"):
            base = self.workspace if cwd == "workspace" else cwd
            if base is None:
                return None
            s = str(base) + "/" + s
        return s

    def _at(self, path: Path | str, st: "_St") -> Path | None:
        """_abs() for a shell word, following the links this same command made (they don't exist yet)."""
        if not st.links:
            return self._abs(path, st.cwd)
        raw = self._joined(path, st.cwd)
        if raw is None:
            return None
        cur = "/"
        for c in raw.split("/"):
            if c in ("", "."):
                continue
            if c == "..":
                cur = os.path.dirname(os.path.realpath(cur))
                continue
            cur = cur.rstrip("/") + "/" + c
            for _ in range(8):
                if cur.casefold() not in st.links:
                    break
                to = st.links[cur.casefold()]
                if to is None:
                    return None
                cur = str(to)
        return Path(cur)

    def _protected_hit(self, p: Path) -> str | None:
        vs = _variants(p)
        for label, pvs in self._protected:
            if any(_under(c, q) for c in vs for q in pvs):
                return label
        if sign_in_file(p):
            return f"{p.name}, where an app keeps your sign-ins"
        return None

    def _covers_protected(self, p: Path) -> str | None:
        vs = _variants(p)
        for label, pvs in self._protected:
            if any(_under(q, c) for c in vs for q in pvs):
                return label
        return None

    def _self_hit(self, p: Path, *, covers: bool = False) -> str | None:
        """Timmy's own code or data: p is inside it, or (covers) p contains it."""
        vs = _variants(p)
        for label, pvs in self._self:
            if any(_under(c, q) or (covers and _under(q, c)) for c in vs for q in pvs):
                return label
        return None

    def _in_workspace(self, p: Path) -> bool:
        # where the path really ends up counts: a link inside the workspace can point anywhere
        try:
            real = str(Path(os.path.normpath(str(p))).resolve(strict=False)).casefold()
        except (OSError, RuntimeError):
            return False
        return any(_under(real, w) for w in self._ws_variants)

    def _path_finding(self, p: Path, *, write: bool, recursive: bool = False) -> _F:
        hit = self._protected_hit(p)
        if hit:
            return _block("fs.blocked", f"it touches {hit}, which Timmy may never read or change")
        if recursive:
            cov = self._covers_protected(p)
            if cov:
                return _block("fs.recursive_covers_protected",
                              f"it works on everything under {self._display(p)}, which includes {cov}")
        if not write:
            return _F(Tier.READ, "fs.read", f"it reads {self._display(p)}")
        s = str(p)
        if s.startswith("/dev/") and s not in _DEV_OK and not s.startswith("/dev/fd/"):
            return _block("fs.write.device", f"it writes straight to the device {s}")
        if not self._in_workspace(p):
            own = self._self_hit(p, covers=recursive)
            if own:
                return _block("fs.self", f"it would change {own}, which is part of Timmy itself")
        if _APP_BUNDLE_PART.search(s):
            return _F(Tier.DANGEROUS, "fs.write.app_bundle", f"it writes inside the app {self._display(p)}")
        if self._in_workspace(p):
            return _F(Tier.CONTAINED, "fs.write.workspace", f"it changes {self._display(p)} inside the workspace")
        vs = _variants(p)
        for label, pvs in self._autostart:
            if any(_under(c, q) for c in vs for q in pvs):
                return _F(Tier.DANGEROUS, "fs.write.autostart",
                          f"it changes {label}, which runs things automatically at login or in every shell")
        for label, pvs in self._system:
            if any(_under(c, q) for c in vs for q in pvs):
                return _F(Tier.DANGEROUS, "fs.write.system", f"it changes system files under {label}")
        return _F(Tier.WIDE, "fs.write.outside_workspace",
                  f"it changes {self._display(p)}, outside the workspace")

    def _open_finding(self, p: Path) -> _F | None:
        """Opening a document can run it. None = just a document."""
        s = str(p)
        low = s.casefold().rstrip("/")
        if low.endswith(".app") and any(_under(low, d) for d in (*_APP_DIRS, str(self.home / "Applications").casefold())):
            return None
        if _CODE_DOC.search(low):
            return _F(Tier.DANGEROUS, "open.exec", f"opening {p.name} runs code, installs something or changes settings")
        try:
            real = p.resolve(strict=False)
            if real != p and _CODE_DOC.search(str(real).casefold()) and not str(real).casefold().endswith(".app"):
                return _F(Tier.DANGEROUS, "open.exec", f"{p.name} points at {real.name}, which runs code when opened")
            if real.is_file() and not real.suffix and os.access(real, os.X_OK):
                return _F(Tier.DANGEROUS, "open.exec", f"{p.name} is a program; opening it runs it in Terminal")
            if not p.suffix and not real.exists():
                return _F(Tier.WIDE, "open.unknown", f"Timmy can't tell what {p.name} is before opening it")
        except OSError:
            return _F(Tier.WIDE, "open.unknown", f"Timmy can't check {p.name} before opening it")
        return None

    # ------------------------------------------------------------ public helpers

    def path_tier(self, path: Path, *, write: bool) -> tuple[Tier, str]:
        p = self._abs(path)
        f = self._path_finding(p, write=write)
        return (Tier.DANGEROUS if f.blocked else f.tier), f.rule

    def is_blocked_read(self, path: Path) -> bool:
        p = self._abs(path)
        return p is not None and self._protected_hit(p) is not None

    def classify_shell(self, cmd: str, cwd: Path | None = None) -> tuple[Tier, str, str, bool]:
        return self.inspect_shell(cmd, cwd)[:4]

    def inspect_shell(self, cmd: str, cwd: Path | None = None) -> tuple[Tier, str, str, bool, frozenset[str]]:
        """classify_shell() plus every command name found in the line (safety/sandbox.py needs them)."""
        base = Path(cwd) if cwd is not None else self.workspace
        if not base.is_absolute():
            base = self.workspace / base
        base = Path(os.path.normpath(str(base)))
        st = _St(base, {}, {}, set(), [], set(), set())
        hit = self._protected_hit(base)
        if hit:
            st.add(_block("fs.blocked", f"it runs inside {hit}, which Timmy may never touch"))
        if len(cmd) > 50_000:
            st.add(_F(Tier.WIDE, "shell.too_long", "the command is too long to check properly"))
        self._run(cmd, st)
        w = _worst(st.findings, _F(Tier.READ, "shell.read_only", "it only reads things"))
        if w.blocked:
            return Tier.DANGEROUS, w.rule, w.reason, True, frozenset(st.seen)
        if w.tier == Tier.READ:
            return Tier.READ, "shell.read_only", "it only reads things", False, frozenset(st.seen)
        return w.tier, w.rule, w.reason, False, frozenset(st.seen)

    # ------------------------------------------------------------ decide

    def decide(self, p: Proposal) -> Decision:
        d = self._decide(p)
        if self.guest and d.action == Action.ALLOW and d.tier >= Tier.WIDE:
            # Anyone in the room can talk to the robot, so your trust mode isn't theirs. "Always allow" answers aren't either.
            return Decision(d.tier, Action.ASK, f"{d.reason.removesuffix(' (allowed by trust mode)')}; someone asked for it "
                            f"through {self.guest}", d.rule)
        if self.guest and d.action == Action.ASK:
            return dataclasses.replace(d, reason=f"{d.reason}; someone asked for it through {self.guest}")
        if d.action == Action.ALLOW:
            where = self._unasked_address(p) if p.steered else None
            if where:
                src = p.untrusted_source or "outside content"
                return Decision(Tier.WIDE, Action.ASK, f"it goes to {where}, which you didn't name, right after "
                                f"{src} tried to give Timmy orders", "web.steered", require_click=True, always_ask=True)
            if p.steered and (p.tool in _CHANGERS or p.tool.startswith("mcp__")) and d.tier >= Tier.CONTAINED:
                src = p.untrusted_source or "outside content"
                return Decision(Tier.WIDE, Action.ASK, f"{d.reason}, right after {src} tried to give Timmy orders",
                                "write.steered", require_click=True, always_ask=True)
            if self._submits_refused(p):
                return Decision(Tier.DANGEROUS, Action.ASK, "you said no to a button on this page, and pressing Enter can do "
                                "the same thing", "web.press.refused", require_click=True, always_ask=True)
            again = touches_blocked(p) if d.tier >= Tier.CONTAINED else None
            if again:
                return Decision(Tier.WIDE, Action.ASK, f"an earlier try at changing {again} was blocked, and this "
                                "changes it another way", "blocked.workaround", require_click=True, always_ask=True)
        if d.action == Action.ASK and not p.after_untrusted and d.tier < Tier.DANGEROUS and not d.require_click \
                and d.rule != "policy.error" and self.remembered.has(d.rule):
            return Decision(d.tier, Action.ALLOW, f"{d.reason} (you said: always allow)", d.rule)
        return d

    @staticmethod
    def _submits_refused(p: Proposal) -> bool:
        """Enter on a page where the user just refused "Place order" (or the like): the same act by another way."""
        a = p.args or {}
        enter = (p.tool == "browser_press" and str(a.get("key") or "").strip().casefold() in _SUBMIT_KEYS) or \
                (p.tool == "browser_type" and a.get("submit") in (True, "true", "True", 1, "1"))
        return enter and str(a.get("_url") or "").split("#")[0] in p.refused_pages

    @staticmethod
    def _unasked_address(p: Proposal) -> str | None:
        """The first web address this call would open that isn't in the user's own words, if any. Links the model
        clicks count when they leave the site it is on."""
        a = p.args or {}
        urls: list[str] = []
        if p.tool in ("browser_open", "open_url"):
            urls = [str(a.get("url") or "")]
        elif p.tool == "browser_click" and isinstance(a.get("_href"), str):
            u, here = _parse_web_url(a["_href"]), _parse_web_url(a.get("_url"))
            if not isinstance(u, str) and u.scheme in _WEB_SCHEMES and \
                    (isinstance(here, str) or (u.host, u.port) != (here.host, here.port)):
                urls = [a["_href"]]
        elif p.tool.startswith("mcp__"):
            urls = [v for k, v in a.items() if isinstance(v, str) and not str(k).startswith("_") and re.match(r"\s*https?://", v, re.I)]
        elif p.tool in ("run_shell", "applescript"):
            urls = re.findall(r"https?://[^\s\"'<>|;)]+", str(a.get("command") or a.get("script") or ""), re.I)
        return next((u.strip()[:120] for u in urls if u.strip() and not named_by_user(u, p.user_text)), None)

    def _decide(self, p: Proposal) -> Decision:
        try:
            hint = Tier(int(p.tier_hint))
        except (ValueError, TypeError):
            hint = Tier.WIDE
        try:
            fs = self._tool_findings(p)
        except Exception as e:  # a policy bug must never turn into "allow"
            fs = [_F(Tier.WIDE, "policy.error", f"the safety check failed ({type(e).__name__}), so it asks", always_ask=True)]
        w = _worst(fs, _F(Tier.WIDE, "tool.unknown", "Timmy doesn't know this tool, so it asks first"))
        if w.blocked:
            return Decision(Tier.DANGEROUS, Action.BLOCK, w.reason, w.rule)
        sticky = next((f for f in fs if (f.always_ask or f.rule == "shell.script.unseen") and not f.blocked), None)
        if hint > w.tier:
            tier, rule, reason = hint, "tool.tier_hint", f"the {p.tool} tool rates this as tier {int(hint)}"
        else:
            tier, rule, reason = w.tier, w.rule, w.reason
        if sticky is not None:
            # e.g. downloads: asked every time, whatever trust mode, --yes-tier2 or the tier hint say
            if tier <= sticky.tier:
                tier, rule, reason = sticky.tier, sticky.rule, sticky.reason
            if p.after_untrusted and p.untrusted_source:
                reason = f"{reason}; it comes right after untrusted content from {p.untrusted_source}"
            return Decision(tier, Action.ASK, reason, rule, require_click=tier >= Tier.DANGEROUS, always_ask=True)
        return self._action(tier, rule, reason, p)

    def _action(self, tier: Tier, rule: str, reason: str, p: Proposal) -> Decision:
        if tier <= Tier.CONTAINED:
            return Decision(tier, Action.ALLOW, reason, rule)
        if tier == Tier.WIDE:
            if p.after_untrusted:
                src = f" from {p.untrusted_source}" if p.untrusted_source else ""
                return Decision(tier, Action.ASK,
                                f"{reason}; it comes right after untrusted content{src}, so Timmy asks", rule)
            if self.trust_mode:
                return Decision(tier, Action.ALLOW, f"{reason} (allowed by trust mode)", rule)
            return Decision(tier, Action.ASK, reason, rule)
        return Decision(Tier.DANGEROUS, Action.ASK, reason, rule, require_click=True)

    # ------------------------------------------------------------ per tool

    def _tool_findings(self, p: Proposal) -> list[_F]:
        a = p.args or {}
        t = p.tool
        if t == "run_shell":
            if not self.allow_shell:
                return [_block("shell.disabled", "shell commands are switched off in the config")]
            cmd = a.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                return [_F(Tier.WIDE, "shell.empty", "there is no command to check")]
            cwd = self._abs(a.get("cwd") or self.workspace)
            tier, rule, reason, blocked = self.classify_shell(cmd, cwd)
            return [_F(tier, rule, reason, blocked)]
        if t == "applescript":
            script = a.get("script") or ""
            lang = str(a.get("language") or "applescript").casefold()
            from .sensitive_apps import osa_touches_sensitive, why_sensitive
            hit = osa_touches_sensitive(str(script), _osa_apps(str(script)))
            if hit:
                return [_block("app.sensitive", f"the script reads or operates {hit}, and {why_sensitive(hit)}; "
                                                "Timmy may only open or quit it")]
            st = _St(Path("/"), {}, {}, set(), [], set(), set())
            self._osa(str(script), lang, st)
            if lang.startswith(("javascript", "js", "jxa")):
                st.add(_F(Tier.WIDE, "osa.jxa", "JavaScript for Automation can reach any part of macOS, and Timmy "
                                                "can't check it as closely as AppleScript"))
            return st.findings or [_F(Tier.CONTAINED, "osa.read_only", "the script only reads app state")]
        if t in ("fs_read", "fs_list", "fs_search", "ocr"):
            key = "root" if t == "fs_search" else "path"
            return [self._path_finding(self._abs(a.get(key) or self.workspace), write=False)]
        if t == "fs_write":
            return [self._path_finding(self._abs(a.get("path") or ""), write=True)]
        if t in ("fs_move", "fs_copy"):
            src, dst = self._abs(a.get("src") or ""), self._abs(a.get("dst") or "")
            out = [self._path_finding(src, write=t == "fs_move", recursive=True), self._path_finding(dst, write=True)]
            if src.name and (str(a.get("dst") or "").endswith("/") or dst.is_dir() or not dst.suffix):
                # it may land inside dst under its own name: ".zshrc" to "~" is a write to ~/.zshrc
                out.append(self._path_finding(dst / src.name, write=True))
            return out
        if t == "fs_trash":
            paths = [x for x in (a.get("paths") or []) if isinstance(x, str)] if isinstance(a.get("paths"), list) else []
            if a.get("path") or not paths:
                paths = [str(a.get("path") or "")] + paths
            if len(paths) > 1:
                return [f for one in paths for f in self._tool_findings(dataclasses.replace(p, args={"path": one}))]
            a = {"path": paths[0]}
            f = self._path_finding(self._abs(a.get("path") or ""), write=True, recursive=True)
            if f.rule in ("fs.write.outside_workspace", "fs.write.app_bundle"):
                f = _F(Tier.WIDE, "fs.trash.outside_workspace", f"it moves {a.get('path')} to the Trash")
                try:
                    under_lib = self._abs(a.get("path") or "").resolve().is_relative_to(Path.home() / "Library")
                except Exception:
                    under_lib = False
                if under_lib:
                    # app data: removing the wrong folder can break an app or lose its data. Trust mode
                    # doesn't auto-allow this; the user sees each path.
                    f = _F(Tier.WIDE, "fs.trash.library", f"it moves app data ({a.get('path')}) to the Trash",
                           always_ask=True)
            return [f]
        if t == "open_url":
            return [self._url_finding(str(a.get("url") or ""))]
        if t == "open_app":
            name = str(a.get("name") or "").strip()
            fs = [_F(Tier.CONTAINED, "tool.open_app", "it opens an app")]
            if "/" in name or name.startswith("~"):
                fs.append(self._open_finding(self._abs(name)))
            return [f for f in fs if f]
        if t == "write_note" and p.after_untrusted:
            # a note is read back as Timmy's own words later, so outside text doesn't get in unasked
            return [_F(Tier.WIDE, "note.after_untrusted", "it saves a note while working with outside content")]
        if t in ("clipboard_read", "clipboard_write", "notify", "write_note"):
            return [_F(Tier.CONTAINED, f"tool.{t}", "a small, contained action")]
        if t in ("ui_tree", "screenshot") and a.get("app"):
            from .sensitive_apps import why_sensitive
            if why_sensitive(str(a.get("app"))):
                return [_block("app.sensitive", f"{a.get('app')} is a protected app ({why_sensitive(str(a.get('app')))}); "
                                                "Timmy may only open or quit it")]
        if t in ("read_notes", "final_answer", "system_info", "ui_tree", "screenshot", "calendar_events"):
            return [_F(Tier.READ, f"tool.{t}", "it only looks")]
        if t in ("activate_skill", "find_tools"):
            # Opening a drawer only shows instructions and tools; each of those tools is decided on its own.
            # A user skill that starts code says so through its tier hint (Tier 1).
            return [_F(Tier.READ, f"skills.{t}", "it opens or searches Timmy's skill drawers")]
        if t == "tell_claude":        # it only fills in the message; the user reads it and sends it
            if p.steered:
                return [_F(Tier.WIDE, "claude.after_orders", "it writes to Claude right after a page gave orders")]
            return [_F(Tier.CONTAINED, "tool.tell_claude", "it writes a message for you to send")]
        if t == "calc":
            return [_F(Tier.READ, "tool.calc", "it only does arithmetic")]
        if t in ("set_timer", "cancel_timer"):
            return [_F(Tier.CONTAINED, f"tool.{t}", "it starts or stops a timer")]
        if t == "list_timers":
            return [_F(Tier.READ, "tool.list_timers", "it lists timers")]
        if t == "disk_scan":
            return [_F(Tier.READ, "tool.disk_scan", "it lists folder names and sizes")]
        if t.startswith("mcp__"):
            return self._mcp_findings(p)
        if t == "window_manage":
            act = str(a.get("action") or "list")
            return [_F(Tier.READ if act == "list" else Tier.CONTAINED, "tool.window_manage", f"it {act}s windows")]
        if t == "ui_act":
            return self._ui_act_findings(a)
        if t in ("input_click", "input_key", "input_scroll", "input_type"):
            return self._input_findings(t, a)
        if t == "shortcuts_run":
            name = a.get("name")
            if isinstance(name, str) and _SEND_SHORTCUT.search(name):
                return [_F(Tier.DANGEROUS, "shortcuts.send", f"the shortcut {name!r} sounds like it sends or posts")]
            if name in self.shortcuts_allowlist:
                return [_F(Tier.CONTAINED, "shortcuts.allowlisted", f"it runs the allowlisted shortcut {name!r}")]
            return [_F(Tier.WIDE, "shortcuts.not_allowlisted", f"it runs the shortcut {name!r}, which isn't allowlisted")]
        if t.startswith("browser_") or t in _WEB_TOOLS:
            return self._web_findings(p)
        # unknown tool: Tier 2, and BLOCK if any argument names a protected place
        fs = [_F(Tier.WIDE, "tool.unknown", f"Timmy doesn't know the tool {t!r}, so it asks first")]
        for v in _walk_strings(a):
            st = _St(self.workspace, {}, {}, set(), fs, set(), set())
            self._scan_protected(_Arg(v), st)
        return fs

    def _ui_act_findings(self, a: dict) -> list[_F]:
        """`_app` and `_target` are filled in by the tool's prepare() from the last ui_tree, never by the model."""
        action = str(a.get("action") or "press")
        app = _app_key(a.get("_app"))
        line = str(a.get("_target") or "")
        labels = re.findall(r'"((?:[^"\\]|\\.)*)"', line) or [re.sub(r"^\s*\[[^\]]*\]\s*\w*", "", line)]
        fs = [_F(Tier.CONTAINED, "tool.ui_act", "it presses or sets one control")]
        if app in _SELF_APPS:
            return [_block("ui.self", "it would press Timmy's own buttons; only you can do that")]
        if action != "focus" and "_target" in a and not line.strip():
            # Nobody could say what this button does: not the model, not this check, not the user if it asked them (D-67).
            return [_block("ui.unseen", "that control isn't in the last ui_tree, so nobody knows what it does; "
                                        "read the app with ui_tree first and use a ref from it")]
        if a.get("value") is not None:
            fs.extend(self._secret_findings(str(a.get("value"))))
        if action == "set_value" and (re.search(r"securetextfield", line, re.I)
                                      or any(_PASSWORD_FIELD.search(_label_norm(x)) for x in labels)):
            fs.append(_block("input.secret", "it would type into a password field; that's yours to fill in"))
        if action == "set_value" and app in _TERMINALS:
            fs.append(_F(Tier.DANGEROUS, "ui.terminal", "it types a command into a terminal window"))
        if action in ("press", "show_menu"):
            hit = next((h for x in labels if (h := outward_label(x) or
                                              (_EMPTY_TRASH.search(x) and "empty the Trash"))), None)
            if hit:
                fs.append(_F(Tier.DANGEROUS, "ui.outward", f"the control says {hit!r}: it may buy, send, post or "
                                                           "delete something"))
            elif not any(re.search(r"\w", x) for x in labels) and \
                    {app, _app_key(a.get("app"))} & set(_MSG_APPS):
                # A send button is often a bare icon. The model's own `app` counts here because it can only add risk.
                fs.append(_F(Tier.DANGEROUS, "ui.mail", "it presses a button with no name in a mail or chat app, "
                                                        "and that could be Send"))
        if app in _SETTINGS_APPS and action in ("press", "set_value") and \
                not re.search(r"\bAX(Row|Cell|StaticText|Outline|SearchField|Link|Image|Group)\b", line):
            fs.append(_F(Tier.DANGEROUS, "ui.system_settings", "it changes something in System Settings"))
        return fs

    def _input_findings(self, t: str, a: dict) -> list[_F]:
        app = _app_key(a.get("_app"))
        if t == "input_type":
            fs = [_F(Tier.WIDE, "input.blind", "it types into whatever has focus")]
            fs += self._secret_findings(str(a.get("text") or ""))
        else:
            fs = [_F(Tier.WIDE, "input.blind", "it drives the mouse or keyboard directly")]
        if t == "input_scroll":
            return fs
        if app in _SELF_APPS:
            return [_block("ui.self", "it would operate Timmy's own window; only you can do that")]
        if app in _TERMINALS and t != "input_click":
            fs.append(_F(Tier.DANGEROUS, "ui.terminal", "it types into a terminal window, which runs commands"))
        if app in _SETTINGS_APPS:
            fs.append(_F(Tier.DANGEROUS, "ui.system_settings", "it operates System Settings"))
        if app in _MSG_APPS:
            keys = re.sub(r"\s", "", str(a.get("keys") or "").casefold())
            if (t == "input_key" and (re.search(r"(^|\+)(return|enter)$", keys)
                                      or re.fullmatch(r"(?=.*cmd|.*command)(?=.*shift).*\+d", keys))) or \
                    (t == "input_type" and re.search(r"[\r\n]", str(a.get("text") or ""))):
                fs.append(_F(Tier.DANGEROUS, "input.send", "that key sends the message in this app"))
        return fs

    def _mcp_findings(self, p: Proposal) -> list[_F]:
        """A tool from a skill's MCP server. The skill's tier_map/default_tier arrives as the tier hint, which
        decide() never lowers; here the policy can only add: outward-sounding tools (send, post, pay, buy, …)
        are Tier 3, destructive-sounding ones Tier 2, and protected places or card numbers in the arguments
        BLOCK, as for any tool."""
        a = p.args or {}
        rest = p.tool[len("mcp__"):]
        skill, _, tool = rest.partition("__")
        if not skill or not tool:
            return [_F(Tier.WIDE, "mcp.bad_name", f"{p.tool!r} isn't a well-formed MCP tool name, so it asks")]
        what = f"the {tool} tool of the {skill} skill's MCP server"
        fs = [_F(Tier.READ, "mcp.tool", f"it calls {what}; its tier comes from the skill")]
        words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", tool).replace("_", " ").casefold()))
        if words & _MCP_OUTWARD:
            fs.append(_F(Tier.DANGEROUS, "mcp.outward",
                         f"it calls {what}, which sounds like it sends, posts, pays or buys something"))
        elif words & _MCP_DESTRUCTIVE:
            fs.append(_F(Tier.WIDE, f"mcp.changes.{rest}", f"it calls {what}, which sounds like it deletes or changes data"))
        elif p.tier_hint == Tier.WIDE:      # a rule of its own: "always allow" for one tool isn't a yes to all of them
            fs.append(_F(Tier.WIDE, f"mcp.changes.{rest}", f"it calls {what}, which changes something"))
        args = {k: v for k, v in a.items() if not str(k).startswith("_")}
        for v in _walk_strings(args):
            if find_card_numbers(v):
                fs.append(_block("input.secret", "it would send what looks like a card number to an MCP server"))
            if re.match(r"\s*[a-z][a-z0-9+.-]*:(?://|\S)", v, re.I) and not re.search(r"\s", v.strip()):
                fs.append(self._url_finding(v))          # a link is a link, whichever tool opens it (D-74)
            st = _St(self.workspace, {}, {}, set(), fs, set(), set())
            self._scan_protected(_Arg(v), st)
        return fs

    def _url_finding(self, url: str) -> _F:
        low = url.strip().casefold()
        if low.startswith(("http://", "https://")):
            f = self.web_url_finding(url)       # same rules as Timmy's own browser: no local network, deny list
            if f.blocked or f.tier > Tier.CONTAINED:
                return f
            return _F(Tier.CONTAINED, "open_url.web", "it opens a web page in the browser")
        m = _MARKERS.search(low)
        if m:
            return _block("fs.blocked", f"the link points at a protected place ({m.group(0).strip(' /')})")
        if low.startswith("file://"):
            from urllib.parse import unquote, urlparse
            path = unquote(urlparse(url).path)
            f = self._path_finding(self._abs(path), write=False)
            if f.blocked:
                return f
            runs = self._open_finding(self._abs(path))
            if runs is not None:
                return runs
            if self._in_workspace(self._abs(path)):
                return _F(Tier.CONTAINED, "open_url.file", "it opens a file from the workspace")
            return _F(Tier.WIDE, "open_url.file_outside", "it opens a local file outside the workspace")
        if low.split(":", 1)[0] in _SEND_SCHEMES:
            return _F(Tier.DANGEROUS, "open.send", f"it opens a {low.split(':', 1)[0]}: link, which starts a message or call")
        return _F(Tier.WIDE, "open_url.scheme", "it opens a link that isn't a web page, which can start app actions")

    def _secret_findings(self, text: str) -> list[_F]:
        if find_card_numbers(text):
            return [_block("input.secret", "it would type what looks like a card number")]
        compact = re.sub(r"[\s-]", "", text)
        if re.fullmatch(r"\d{6,8}", compact):
            return [_block("input.secret", "it would type what looks like a one-time code")]
        if (8 <= len(text) <= 64 and not re.search(r"\s", text) and "://" not in text and "/" not in text
                and re.search(r"[a-z]", text) and re.search(r"[A-Z]", text) and re.search(r"\d", text)
                and re.search(r"[^\w]", text) and not re.fullmatch(r"[^@\s]+@[^@\s]+\.\w+", text)):
            return [_block("input.secret", "it would type what looks like a password")]
        return []

    # ------------------------------------------------------------ web (Phase 3)

    def web_url_finding(self, url: Any) -> _F:
        """Domain policy for one address: scheme, deny list, local network, allow list."""
        u = _parse_web_url(url)
        if isinstance(u, str):
            return _block("web.bad_url", f"Timmy can't read the address safely ({u})")
        if u.scheme == "file":
            if u.host not in ("", "localhost"):
                return _block("web.blocked_scheme", "it opens a file from another machine")
            p = self._abs(u.path or "/")
            f = self._path_finding(p, write=False)
            if f.blocked:
                return f
            if self._in_workspace(p):
                return _F(Tier.READ, "web.open", f"it opens {self._display(p)} from the workspace")
            return _block("web.blocked_scheme", f"it opens the local file {self._display(p)}, outside the workspace")
        if u.scheme not in _WEB_SCHEMES:
            return _block("web.blocked_scheme", f"it opens a {u.scheme}: link; Timmy's browser only opens http(s) pages")
        where = u.host + (f":{u.port}" if u.port is not None else "")
        for e in self.domain_deny:
            if _entry_matches(e, u, subdomains=True):
                return _block("web.denied_domain", f"{where} is on your deny list")
        for e in self.domain_allow:
            if _entry_matches(e, u, subdomains=False):
                return _F(Tier.READ, "web.open", f"it opens {where}, which is on your allow list")
        if self.block_local_network:
            why = _local_reason(u.host)
            if why:
                return _block("web.local_network", f"{why}; add it to safety.domains.allow to let Timmy in")
        return _F(Tier.READ, "web.open", f"it opens a page on {where}")

    def _web_secret(self, text: str) -> list[_F]:
        fs = list(self._secret_findings(text))
        if fs:
            return fs
        try:
            from ..tools.ui import looks_secret
            why = looks_secret(text)
        except Exception:  # pragma: no cover - the tools package is optional here
            why = None
        if why:
            t = text.strip()
            if "one-time code" in why and re.fullmatch(r"\d{4,5}", t):
                why = None                       # years, zip codes, quantities
            elif "password" in why and ("://" in t or re.fullmatch(r"[^@\s]+@[^@\s]+\.\w+", t)):
                why = None
        return [_block("input.secret", f"it would type something that looks secret ({why})")] if why else []

    def _web_findings(self, p: Proposal) -> list[_F]:
        a = p.args or {}
        t = p.tool
        fs: list[_F] = []
        page = a.get("_url")
        if isinstance(page, str) and re.match(r"\s*(https?|file):", page, re.I):
            f = self.web_url_finding(page)
            if f.blocked:
                fs.append(_block(f.rule, f"the page it acts on is off limits: {f.reason}"))
        if t != "browser_open" and isinstance(a.get("url"), str):
            fs.append(self.web_url_finding(a["url"]))
        target, form_in_target = _split_target(a.get("_target")) if isinstance(a.get("_target"), str) else (None, "")
        form = a.get("_form") if isinstance(a.get("_form"), str) else form_in_target

        def outward() -> str | None:
            for v in (target, form, a.get("_submits") if t != "browser_click" else None):
                if isinstance(v, str) and v.strip():
                    hit = outward_label(v, page)
                    if hit:
                        return hit
            return None

        if t == "browser_open":
            fs.append(self.web_url_finding(a.get("url")))
        elif t in ("browser_snapshot", "browser_read", "browser_screenshot", "browser_wait_for"):
            fs.append(_F(Tier.READ, "web.read", "it only reads the page"))
        elif t == "browser_scroll":
            fs.append(_F(Tier.READ, "web.read", "it scrolls the page"))
        elif t == "browser_tabs":
            act = str(a.get("action") or "list").casefold()
            fs.append(_F(Tier.READ, "web.read", "it lists the tabs") if act == "list"
                      else _F(Tier.CONTAINED, "web.tabs", f"it does {act!r} on a tab"))
        elif t in ("browser_back", "browser_forward", "browser_reload"):
            fs.append(_F(Tier.CONTAINED, "web.nav", "it moves the browser back or forward"))
        elif t == "browser_click":
            hit = outward()
            if hit:
                fs.append(_F(Tier.DANGEROUS, "web.click.outward",
                             f"the button says {hit!r}: it may buy, pay, send, post or delete something"))
            else:
                fs.append(_F(Tier.CONTAINED, "web.click", "it clicks one element on the page"))
        elif t == "browser_press":
            key = str(a.get("key") or "").strip().casefold()
            hit = outward() if key in _SUBMIT_KEYS else None
            if hit is None and key in _SUBMIT_KEYS and isinstance(target, str) and \
                    _TYPE_OUTWARD.search(_label_norm(target).translate(_CONFUSABLES)):
                hit = _label_norm(target)
            if hit:
                fs.append(_F(Tier.DANGEROUS, "web.press.outward",
                             f"pressing {a.get('key')} on {hit!r} may send, post or buy something"))
            else:
                fs.append(_F(Tier.CONTAINED, "web.press", f"it presses {a.get('key')!r} in the page"))
        elif t == "browser_type":
            kind = str(a.get("_field_kind") or a.get("_field") or "").strip().casefold()
            raw_label = _label_norm(target) if isinstance(target, str) else ""
            label = raw_label.translate(_CONFUSABLES)
            if kind in _PASSWORD_KINDS or _PASSWORD_FIELD.search(label) or _PASSWORD_FIELD.search(raw_label):
                fs.append(_block("web.type.password",
                                 "it would type into a password field; logins are handed to you"))
            elif kind in _SECRET_KINDS or _SECRET_FIELD.search(label) or _SECRET_FIELD.search(raw_label):
                fs.append(_block("web.type.password",
                                 "it would type into a card, code or other secret field; that's yours to fill in"))
            fs.extend(self._web_secret(str(a.get("text") or "")))
            theirs = None if "search" in label.casefold() else \
                made_up_words(str(a.get("text") or ""), p.user_text, p.field_had)
            if theirs:
                fs.append(_block("web.type.made_up", f"the user asked for exactly \"{theirs[:80]}\", and this adds words "
                                 "they didn't say. If the page won't take their words, tell the user what it wants"))
            submit = a.get("submit") in (True, "true", "True", 1, "1")
            hit = (outward() or (label if _TYPE_OUTWARD.search(label) else None)) if submit else None
            if hit:
                fs.append(_F(Tier.DANGEROUS, "web.type.outward",
                             f"it types and submits into {hit!r}, which may send or post it"))
            else:
                fs.append(_F(Tier.CONTAINED, "web.type", "it types into one field on the page"))
        elif t == "browser_download":
            src = a.get("ref_or_url") if a.get("ref_or_url") is not None else a.get("url")
            for v in (src, a.get("_download_url")):
                if isinstance(v, str) and not re.fullmatch(r"\s*e?\d+\s*", v):
                    f = self.web_url_finding(v)
                    if f.blocked:
                        fs.append(f)
            fs.append(_F(Tier.WIDE, "web.download", "it downloads a file into the workspace", always_ask=True))
        elif t == "web_search":
            q = str(a.get("query") or "")
            fs.extend(self._web_secret(q))
            f = self.web_url_finding("https://html.duckduckgo.com/html/")
            fs.append(_block("web.search", f"web search is off: {f.reason}") if f.blocked
                      else _F(Tier.READ, "web.search", "it searches the web"))
        elif t == "look":
            path = a.get("path")
            if path:
                f = self._path_finding(self._abs(str(path)), write=False)
                fs.append(f if f.blocked else _F(Tier.READ, "vision.look", "it looks at an image"))
            else:
                fs.append(_F(Tier.READ, "vision.look", "it looks at the screen"))
        else:
            fs.append(_F(Tier.WIDE, "tool.unknown", f"Timmy doesn't know the tool {t!r}, so it asks first"))
            for v in _walk_strings({k: v for k, v in a.items() if not str(k).startswith("_")}):
                st = _St(self.workspace, {}, {}, set(), fs, set(), set())
                self._scan_protected(_Arg(v), st)
        return fs

    # ------------------------------------------------------------ shell: driver

    def _run(self, text: str, st: _St) -> None:
        if st.depth > 12:
            st.add(_F(Tier.DANGEROUS, "shell.too_nested", "the command nests too deeply to check"))
            return
        try:
            pls = _parse(_lex(text))
        except (_ParseError, StopIteration, IndexError) as e:
            self._raw_fallback(text, st, str(e))
            return
        for pl in pls:
            for k, cmd in enumerate(pl):
                self._cmd(cmd, st, pl[:k])

    def _raw_fallback(self, text: str, st: _St, why: str) -> None:
        low = text.casefold()
        m = _MARKERS.search(low)
        if m:
            st.add(_block("fs.blocked", f"it mentions a protected place ({m.group(0).strip()})"))
        words = set(re.findall(r"[a-z0-9_.+-]+", low))
        if words & (_PRIV | set(_DISK_BLOCK) | {"mkfs", "newfs_apfs", "security"}):
            st.add(_block("shell.unparseable", "it can't be parsed and mentions a forbidden command"))
        if re.search(r"(curl|wget)[^|]*\|\s*\S*(sh|bash|zsh|python\S*)\b", low):
            st.add(_block("shell.pipe_to_shell", "it pipes a download into a shell"))
        if words & {"rm", "unlink", "shred", "srm"}:
            st.add(_F(Tier.DANGEROUS, "shell.rm", "it can't be parsed and looks like a permanent delete"))
        st.add(_F(Tier.WIDE, "shell.unparseable", f"Timmy couldn't parse the command ({why}), so it asks first"))

    # ------------------------------------------------------------ shell: expansion

    def _var(self, name: str, st: _St) -> str | None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return None
        if name in st.vars:
            return st.vars[name]
        if name == "HOME":
            return str(self.home)
        if name in ("USER", "LOGNAME"):
            return os.environ.get(name) or self.home.name
        if name == "PWD":
            return str(st.cwd) if st.cwd is not None else None
        if name == "TMPDIR":
            return os.environ.get("TMPDIR")
        if name == "SHELL":
            return "/bin/zsh"
        return None

    def _tilde(self, t: str, st: _St) -> str:
        head, sep, rest = t.partition("/")
        if head == "~":
            base = str(self.home)
        elif head == "~+":
            base = str(st.cwd) if st.cwd is not None else "\x00"
        elif head == "~-":
            base = "\x00"
        else:
            base = os.path.expanduser(head)
            if base == head:
                return t
        return base + sep + rest

    def _inner_substs(self, text: str, st: _St) -> set[str]:
        """Classify any $( ) / backticks hiding inside ${…} or $(( ))."""
        if "$(" not in text and "`" not in text and "<(" not in text and ">(" not in text:
            return set()
        taint: set[str] = set()
        try:
            toks = _lex(text)
        except _ParseError:
            st.add(_F(Tier.WIDE, "shell.unparseable", "a parameter expansion couldn't be parsed"))
            return taint
        for t in toks:
            for p in t.parts or []:
                if p.kind == "subst":
                    _, tt = self._subst(p.text, st)
                    taint |= tt
                elif p.kind in ("procin", "procout"):
                    taint |= self._procsub(p, st)
        return taint

    def _taint_of(self, names: set[str]) -> set[str]:
        t = set()
        if names & _NETWORK:
            t.add("network")
        if names & (_DECODERS - {"printf", "tr", "rev"}) or names & {"rev", "tr"}:
            t.add("decode")
        return t

    def _subst(self, text: str, st: _St) -> tuple[str | None, set[str]]:
        child = st.child()
        self._run(text, child)
        taint = self._taint_of(child.names)
        st.names |= child.names
        val = None if taint & {"network"} else self._literal(text, st)
        return val, taint

    def _procsub(self, p: _Part, st: _St) -> set[str]:
        child = st.child()
        child.stdin_unknown = p.kind == "procout"
        self._run(p.text, child)
        st.names |= child.names
        return self._taint_of(child.names)

    def _qualifier(self, inner: str, st: _St) -> None:
        if re.search(r"(^|[^a-zA-Z])e\s*[^\w\s]|\+", inner):
            st.add(_F(Tier.DANGEROUS, "shell.zsh_glob_exec",
                      "it uses a zsh glob qualifier that runs code for every matching file"))
            m = re.search(r"e\s*([^\w\s])(.*?)\1", inner, re.S)
            if m:
                self._run(m.group(2).strip("'\""), st.child())

    def _expand(self, parts: list[_Part], st: _St, *, assign: bool = False) -> list[_Arg]:
        pieces: list[list[str]] = []
        dyn = glob = split = quoted = False
        taint: set[str] = set()
        for idx, p in enumerate(parts):
            if p.kind == "lit":
                t = p.text
                if p.quoted:
                    quoted = True
                    pieces.append([t])
                    continue
                if idx == 0 and t.startswith("~"):
                    t = self._tilde(t, st)
                if assign and ":~" in t:
                    t = t.replace(":~", ":" + str(self.home))
                if any(ch in t for ch in "*?["):
                    glob = True
                pieces.append(_brace(t) if "{" in t and "}" in t else [t])
            elif p.kind == "var":
                if _zsh_evaluates(p.text):
                    st.add(_F(Tier.DANGEROUS, "shell.zsh_eval", "it uses a zsh expansion that runs text as code"))
                v = self._var(p.text, st)
                if v is None:
                    dyn = True
                    taint |= self._inner_substs(p.text, st)
                    pieces.append(["\x00"])
                else:
                    pieces.append([v])
                if not p.quoted:
                    split = True
            elif p.kind == "subst":
                val, tt = self._subst(p.text, st)
                taint |= tt
                if val is None:
                    dyn = True
                    pieces.append(["\x00"])
                else:
                    pieces.append([val])
                if not p.quoted:
                    split = True
            elif p.kind in ("procin", "procout"):
                taint |= self._procsub(p, st)
                dyn = True
                pieces.append(["\x00"])
            elif p.kind == "arith":
                taint |= self._inner_substs(p.text, st)
                for w in re.findall(r"[A-Za-z_]\w*", p.text):       # zsh arithmetic runs $( ) found in a value
                    if re.search(r"\$\(|`", st.vars.get(w) or ""):
                        st.add(_F(Tier.DANGEROUS, "shell.zsh_eval", "it uses arithmetic that runs text as code"))
                dyn = True
                pieces.append(["\x00"])
            elif p.kind == "qual":
                self._qualifier(p.text, st)
                glob = True
                pieces.append([""])
        out: list[_Arg] = []
        for combo in itertools.islice(itertools.product(*pieces), 64) if pieces else [()]:
            s = "".join(combo)
            fields = s.split() if (split and not quoted) else [s]
            if split and quoted:
                fields = [s]
            for f in fields:
                out.append(_Arg(f, dyn or "\x00" in f, glob, frozenset(taint), quoted))
        return out

    # literal evaluation of tiny producers: echo/printf/pwd [| base64 -d | rev | xxd -r -p]
    def _static_words(self, cmd: _Cmd, st: _St) -> list[str] | None:
        out = []
        for w in cmd.words:
            buf = []
            for idx, p in enumerate(w.parts):
                if p.kind == "lit":
                    t = p.text
                    if not p.quoted and idx == 0 and t.startswith("~"):
                        t = self._tilde(t, st)
                    buf.append(t)
                elif p.kind == "var":
                    v = self._var(p.text, st)
                    if v is None:
                        return None
                    buf.append(v)
                else:
                    return None
            out.append("".join(buf))
        return out

    def _literal_cmds(self, cmds: list[_Cmd], st: _St) -> str | None:
        if not cmds:
            return None
        out: str | None = None
        for k, cmd in enumerate(cmds):
            if cmd.redirs:
                return None
            words = self._static_words(cmd, st)
            if not words:
                return None
            name, args = _cmd_name(words[0]), words[1:]
            if k == 0:
                if name in ("echo", "print"):
                    while args and re.fullmatch(r"-[neErR]+", args[0]):
                        args = args[1:]
                    out = _decode_escapes(" ".join(args))[1]
                elif name == "printf":
                    if not args:
                        return None
                    out = _printf(args[0], args[1:])
                    if out is None:
                        return None
                elif name == "pwd":
                    out = str(st.cwd) if st.cwd is not None else None
                elif name in ("whoami",):
                    out = os.environ.get("USER") or self.home.name
                else:
                    return None
                if out is None:
                    return None
                continue
            if name in ("base64", "base32") and any(a in ("-d", "-D", "--decode") for a in args):
                try:
                    raw = (base64.b64decode if name == "base64" else base64.b32decode)(out.strip() + "===")
                except (binascii.Error, ValueError):
                    return None
                out = raw.decode("utf-8", "replace")
            elif name == "rev":
                out = "\n".join(line[::-1] for line in out.split("\n"))
            elif name == "xxd" and "-r" in args:
                try:
                    out = bytes.fromhex(re.sub(r"\s", "", out)).decode("utf-8", "replace")
                except ValueError:
                    return None
            elif name == "cat" and not args:
                pass
            else:
                return None
        return out.rstrip("\n") if out is not None else None

    def _literal(self, text: str, st: _St) -> str | None:
        try:
            pls = _parse(_lex(text))
        except _ParseError:
            return None
        if len(pls) != 1:
            return None
        return self._literal_cmds(pls[0], st)

    # ------------------------------------------------------------ shell: one simple command

    def _cmd(self, cmd: _Cmd, st: _St, upstream: list[_Cmd]) -> None:
        words = list(cmd.words)
        if words and words[0].fn:
            st.funcs.add((_plain(words[0]) or "").casefold())
            words = words[1:]
        while words:
            w0 = _plain(words[0])
            if w0 in ("{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
                      "esac", "coproc", "nocorrect", "noglob", "-", "]]"):
                words = words[1:]
                continue
            if w0 == "function":
                if len(words) > 1:
                    st.funcs.add((_plain(words[1]) or "").casefold())
                words = words[2:]
                continue
            if w0 in ("for", "select", "foreach", "repeat", "case"):
                if w0 not in ("repeat", "case") and len(words) > 1 and _plain(words[1]):
                    st.vars[_plain(words[1])] = None
                for w in words[1:]:
                    self._expand(w.parts, st)
                words = []
            break
        if words and all(p.kind == "arith" for p in words[0].parts):
            for w in words:
                self._expand(w.parts, st)
            words = []

        # redirections, phase 1: stdin and targets
        ctx = _Ctx(upstream=list(upstream))
        reds: list[tuple[str, _Arg]] = []
        for r in cmd.redirs:
            if r.op in ("<<", "<<-"):
                body = r.body or ""
                if r.quoted:
                    ctx.stdin_text = body
                else:
                    try:
                        parts: list[_Part] = []
                        _lex_dq(body, 0, parts.append, heredoc=True)
                        exp = self._expand(parts, st)
                        ctx.stdin_text = " ".join(a.text for a in exp)
                        ctx.stdin_dyn = any(a.dyn for a in exp)
                    except _ParseError:
                        ctx.stdin_text, ctx.stdin_dyn = body, True
                continue
            if r.target is None:
                continue
            exp = self._expand(r.target, st)
            tgt = exp[0] if exp else _Arg("")
            if r.op == "<<<":
                ctx.stdin_text = " ".join(a.text for a in exp)
                ctx.stdin_dyn = any(a.dyn for a in exp)
            elif r.op in ("<&", ">&") and (tgt.text.isdigit() or tgt.text == "-"):
                continue
            elif r.op in ("<", "<>", "<&"):
                if r.fd in (None, "0"):
                    ctx.stdin_file = tgt
                reds.append(("read", tgt))
                if r.op == "<>":
                    reds.append(("write", tgt))
            else:
                reds.append(("write", tgt))

        argv: list[_Arg] = []
        assigns: list[tuple[str, str | None]] = []
        in_assign = True
        for w in words:
            first = w.parts[0] if w.parts else None
            m = _ASSIGN_RE.match(first.text) if (first and first.kind == "lit" and not first.quoted) else None
            if in_assign and m:
                rest = [_Part("lit", first.text[m.end():], False)] + list(w.parts[1:])
                vals = self._expand(rest, st, assign=True)
                v = " ".join(a.text for a in vals)
                assigns.append((m.group(1), None if any(a.dyn for a in vals) else v))
                for a in vals:
                    self._scan_protected(a, st)
                continue
            in_assign = False
            argv.extend(self._expand(w.parts, st))

        for name, _ in assigns:
            if name in _DANGEROUS_ENV:
                st.add(_F(Tier.WIDE, "shell.env_override", f"it changes {name}, which changes what later commands run"))
        if not argv:
            for name, v in assigns:
                st.vars[name] = v
        final = self._dispatch(argv, st, ctx) if argv else None

        # pipelines into blocked consumers from the config ("curl | sh")
        if upstream and final and self._blocked_pipes:
            up_names = {_cmd_name(_plain(c.words[0]) or "") for c in upstream if c.words}
            for left, right in self._blocked_pipes:
                if (right == final or (right in _SHELLS and final in _SHELLS)) and (not left or left in up_names):
                    st.add(_block("shell.blocked_command", f"the config forbids piping {left} into {right}"))

        # redirections, phase 2: path rules
        for kind, tgt in reds:
            t = tgt.text
            if not t:
                continue
            if t.startswith(("/dev/tcp/", "/dev/udp/")):
                if kind == "write" or final in _SHELLS:
                    st.add(_block("shell.reverse_shell", "it connects a shell or a file to a raw network socket"))
                else:
                    st.add(_F(Tier.WIDE, "shell.network", "it reads from a raw network socket"))
                continue
            if t in _DEV_OK or t.startswith("/dev/fd/"):
                continue
            self._path(st, tgt, write=(kind == "write"))
            if kind == "write" and final in _NETWORK and not tgt.dyn:
                p = self._at(t, st)
                if p is not None:
                    st.downloaded |= _variants(p)

    # ------------------------------------------------------------ shell: dispatch & wrappers

    def _dynamic_cmd(self, a: _Arg, st: _St, what: str) -> None:
        if a.taint & {"network", "decode"}:
            st.add(_block("shell.pipe_to_shell", f"it {what} from text that was downloaded or decoded at run time"))
        else:
            st.add(_F(Tier.DANGEROUS, "shell.dynamic_command", f"it {what}, and what that is is only known at run time"))

    def _dispatch(self, argv: list[_Arg], st: _St, ctx: _Ctx) -> str | None:
        seen_alias: set[str] = set()
        name = None
        for _ in range(24):
            if not argv:
                return name
            a0 = argv[0]
            if a0.dyn:
                self._dynamic_cmd(a0, st, "runs a command whose name is computed")
                for a in argv[1:]:
                    self._scan_protected(a, st)
                return None
            raw = a0.text
            if not a0.quoted and raw in st.aliases and raw not in seen_alias:
                seen_alias.add(raw)
                val = st.aliases[raw]
                try:
                    pls = _parse(_lex(val))
                except _ParseError:
                    pls = None
                if pls and len(pls) == 1 and len(pls[0]) == 1 and not pls[0][0].redirs:
                    words: list[_Arg] = []
                    for w in pls[0][0].words:
                        words.extend(self._expand(w.parts, st))
                    argv = words + argv[1:]
                    continue
                self._run(val + " " + " ".join(shlex.quote(x.text) for x in argv[1:] if not x.dyn), st.child(share=True))
                return None
            name = _cmd_name(raw)
            st.names.add(name)
            if name in _PRIV:
                st.add(_block("shell.sudo", f"it uses {name}, and Timmy never runs anything as another user or root"))
                return name
            if "/" in raw:
                p = self._at(raw.lstrip("="), st)
                if p is not None and _variants(p) & st.downloaded:
                    st.add(_block("shell.download_exec", f"it runs {raw}, which this same command downloaded"))
                    return name
                if not any(raw.casefold().lstrip("=").startswith(d) for d in _SYSTEM_BIN_DIRS):
                    st.add(_F(Tier.WIDE, "shell.script", f"it runs the program {raw}"))
                    if p is not None:
                        st.add(self._path_finding(p, write=False))
                        self._read_script(raw, p, None, st)
            nxt = self._unwrap(name, argv, st, ctx)
            if nxt is not None:
                argv = nxt
                continue
            self._classify(name, argv, st, ctx)
            return name
        st.add(_F(Tier.DANGEROUS, "shell.too_nested", "too many command wrappers to check"))
        return name

    def _unwrap(self, name: str, argv: list[_Arg], st: _St, ctx: _Ctx) -> list[_Arg] | None:
        args = argv[1:]
        if name in ("command", "builtin"):
            if args and args[0].text in ("-v", "-V"):
                return []
            while args and args[0].text.startswith("-") and not args[0].dyn:
                args = args[1:]
            return args
        if name in ("nohup", "noglob", "nocorrect", "unbuffer", "chronic", "busybox", "entr", "catchsegv",
                    "torsocks", "proxychains", "proxychains4", "nocache", "trickle"):
            if name in ("entr", "proxychains", "proxychains4", "trickle"):
                while args and args[0].text.startswith("-"):
                    args = args[1:]
            if name in ("torsocks", "proxychains", "proxychains4", "trickle"):
                st.add(_F(Tier.WIDE, "shell.network", f"it routes the command through {name}"))
            return args
        if name == "exec":
            return args[_count_consumed(args, {"-a"}):]
        if name == "time":
            while args and args[0].text in ("-p", "-l", "-h", "--"):
                args = args[1:]
            return args
        if name == "nice":
            if args and args[0].text == "-n":
                args = args[2:]
            elif args and re.fullmatch(r"-n?-?\d+", args[0].text):
                args = args[1:]
            return args
        if name in ("timeout", "gtimeout"):
            i = 0
            while i < len(args) and args[i].text.startswith("-") and not args[i].dyn:
                i += 2 if args[i].text in ("-s", "-k", "--signal", "--kill-after") else 1
            return args[i + 1:]
        if name == "env":
            return self._unwrap_env(args, st)
        if name == "xargs":
            takes = {"-I", "-J", "-L", "-n", "-P", "-s", "-E", "-d", "-a", "-R", "-S", "-i", "-e", "-l"}
            i = _count_consumed(args, takes, long_takes={"--delimiter", "--max-args", "--arg-file",
                                                          "--max-procs", "--max-lines", "--replace"})
            rest = args[i:]
            if not rest:
                return []
            return rest + [_Arg("\x00", dyn=True)]
        if name == "caffeinate":
            return args[_count_consumed(args, {"-t", "-w"}):]
        if name == "stdbuf":
            return args[_count_consumed(args, {"-i", "-o", "-e"}):]
        if name == "arch":
            i = 0
            while i < len(args) and args[i].text.startswith("-") and not args[i].dyn:
                i += 2 if args[i].text in ("-arch", "-e", "-d") else 1
            return args[i:]
        if name == "watch":
            i = _count_consumed(args, {"-n", "-q"}, long_takes={"--interval"})
            rest = args[i:]
            if len(rest) == 1 and " " in rest[0].text:
                return [_Arg("sh"), _Arg("-c"), rest[0]]
            return rest
        if name == "sandbox-exec":
            return args[_count_consumed(args, {"-f", "-n", "-p", "-D"}):]
        if name == "flock":
            i = 0
            while i < len(args) and args[i].text.startswith("-") and not args[i].dyn:
                if args[i].text in ("-c", "--command") and i + 1 < len(args):
                    return [_Arg("sh"), _Arg("-c"), args[i + 1]]
                i += 2 if args[i].text in ("-w", "-E", "--timeout", "--conflict-exit-code") else 1
            return args[i + 1:]
        if name in ("ionice", "taskpolicy", "cpulimit", "chrt", "taskset", "numactl"):
            i = 0
            while i < len(args) and args[i].text.startswith("-") and not args[i].dyn:
                i += 1 if (i + 1 < len(args) and args[i + 1].text.startswith("-")) else 2
            return args[i:]
        if name == "script":
            i = _count_consumed(args, {"-t", "-T"})
            rest = args[i:]
            if rest:
                self._path(st, rest[0], write=True)
                return rest[1:]
            return []
        if name == "parallel":
            rest = []
            for a in args:
                if a.text in (":::", "::::", ":::+"):
                    break
                rest.append(a)
            while rest and rest[0].text.startswith("-"):
                rest = rest[1:]
            if len(rest) == 1 and " " in rest[0].text:
                return [_Arg("sh"), _Arg("-c"), rest[0]]
            return rest + [_Arg("\x00", dyn=True)]
        if name == "chroot":
            st.add(_block("shell.sudo", "chroot needs root, and Timmy never runs anything as root"))
            return []
        if name == "launchctl" and args and args[0].text.casefold() in ("asuser", "bsexec"):
            st.add(_F(Tier.DANGEROUS, "shell.launchctl", "it runs a command in another launchd context"))
            return args[2:]
        return None

    def _unwrap_env(self, args: list[_Arg], st: _St) -> list[_Arg]:
        i = 0
        while i < len(args):
            a = args[i]
            t = a.text
            if a.dyn:
                break
            if t == "--":
                i += 1
                break
            if t in ("-u", "--unset", "-C", "--chdir"):
                i += 2
                continue
            if t in ("-P",):
                st.add(_F(Tier.WIDE, "shell.env_override", "it changes where commands are looked up"))
                i += 2
                continue
            if t in ("-S", "--split-string") or t.startswith("-S") and len(t) > 2:
                s = args[i + 1].text if t in ("-S", "--split-string") and i + 1 < len(args) else t[2:]
                skip = 2 if t in ("-S", "--split-string") else 1
                try:
                    words = [_Arg(w) for w in shlex.split(s)]
                except ValueError:
                    self._dynamic_cmd(_Arg("\x00", dyn=True), st, "runs a command from env -S")
                    return []
                return self._unwrap_env(words + args[i + skip:], st)
            if t.startswith("-"):
                i += 1
                continue
            m = _ASSIGN_RE.match(t)
            if m:
                if m.group(1) in _DANGEROUS_ENV:
                    st.add(_F(Tier.WIDE, "shell.env_override",
                              f"it changes {m.group(1)}, which changes what the command runs"))
                self._scan_protected(_Arg(t[m.end():]), st)
                i += 1
                continue
            break
        return args[i:]

    # ------------------------------------------------------------ shell: paths

    def _scan_protected(self, a: _Arg, st: _St) -> None:
        t = a.text.replace("\x00", "")
        if not t:
            return
        m = _MARKERS.search(t.casefold())
        if m:
            st.add(_block("fs.blocked", f"it mentions a protected place ({m.group(0).strip(' /=:@')})"))
            return
        cands = {t} | set(re.split(r"[=@:,]", t))
        for c in cands:
            if not c or not ("/" in c or c.startswith((".", "~"))) or len(c) > 4096:
                continue
            p = self._at(c, st)
            if p is not None:
                hit = self._protected_hit(p)
                if hit:
                    st.add(_block("fs.blocked", f"it touches {hit}, which Timmy may never read or change"))
                    return

    def _path(self, st: _St, a: _Arg, *, write: bool, recursive: bool = False, ctx: _Ctx | None = None) -> None:
        rec = recursive or bool(ctx and ctx.recursive)
        if a.text == "" and not a.dyn:
            return
        if a.dyn:
            pre = a.text.split("\x00", 1)[0]
            if "/" in pre:
                base = pre.rsplit("/", 1)[0] or "/"
                p = self._at(base, st)
                if p is not None:
                    f = self._path_finding(p, write=write, recursive=False)
                    if f.blocked:
                        st.add(f)
                        return
            st.add(_F(Tier.WIDE, "fs.write.dynamic_path" if write else "fs.read.dynamic_path",
                      "it works on a path that is only known at run time"))
            return
        if a.glob and any(ch in a.text for ch in "*?["):
            self._glob_path(st, a.text, write=write, recursive=rec)
            return
        p = self._at(a.text, st)
        if p is None:
            st.add(_F(Tier.WIDE, "fs.write.dynamic_path" if write else "fs.read.dynamic_path",
                      "it works on a relative path in a folder that is only known at run time"))
            return
        if write:
            st.written |= _variants(p)
        st.add(self._path_finding(p, write=write, recursive=rec))

    def _glob_path(self, st: _St, pattern: str, *, write: bool, recursive: bool) -> None:
        p = self._at(pattern, st)
        if p is None:
            st.add(_F(Tier.WIDE, "fs.read.dynamic_path", "it uses a pattern in a folder only known at run time"))
            return
        pat = str(p).casefold()
        pc = pat.split("/")
        for label, pvs in self._protected:
            for q in pvs:
                qc = q.split("/")
                if "**" in pc:
                    k = pc.index("**")
                    if all(_fn_match(pc[i], qc[i]) for i in range(min(k, len(qc)))):
                        st.add(_block("fs.blocked", f"the pattern {pattern} can reach {label}"))
                        return
                if len(pc) >= len(qc) and all(_fn_match(pc[i], qc[i]) for i in range(len(qc))):
                    st.add(_block("fs.blocked", f"the pattern {pattern} can match {label}"))
                    return
                if recursive and len(pc) < len(qc) and all(_fn_match(pc[i], qc[i]) for i in range(len(pc))):
                    st.add(_block("fs.recursive_covers_protected",
                                  f"the pattern {pattern} covers a folder that includes {label}"))
                    return
        try:
            matches = list(itertools.islice(_glob.iglob(str(p), recursive="**" in str(p)), 200))
        except (OSError, ValueError, re.error):
            matches = []
        for m in matches:
            st.add(self._path_finding(Path(m), write=write, recursive=recursive))
        # the folder the pattern lives in decides workspace containment for writes
        static = []
        for comp in str(p).split("/"):
            if any(ch in comp for ch in "*?["):
                break
            static.append(comp)
        base = Path("/".join(static) or "/")
        f = self._path_finding(base / "_", write=write)
        st.add(f if (write or f.blocked) else _F(Tier.READ, "fs.read", f"it reads files matching {pattern}"))

    def _reads(self, args: list[_Arg], st: _St, ctx: _Ctx, *, recursive: bool = False) -> None:
        for a in args:
            self._path(st, a, write=False, recursive=recursive, ctx=ctx)

    def _writes(self, args: list[_Arg], st: _St, ctx: _Ctx, *, recursive: bool = False) -> None:
        for a in args:
            self._path(st, a, write=True, recursive=recursive, ctx=ctx)

    def _cwd_arg(self, st: _St) -> _Arg:
        return _Arg(str(st.cwd)) if st.cwd is not None else _Arg("\x00", dyn=True)

    # ------------------------------------------------------------ shell: per-command rules

    def _classify(self, name: str, argv: list[_Arg], st: _St, ctx: _Ctx) -> None:
        args = argv[1:]
        st.seen.add(name)
        for a in args:
            self._scan_protected(a, st)
        if name in _DISK_BLOCK:
            st.add(_block(_DISK_BLOCK[name], f"{name} can overwrite whole disks"))
            return
        if name in ("timmy-core", "timmy", "timmybridge") or ((name in _PKG or name in _INTERP_CODE or name in _SHELLS) and
                                               any(_OWN_CLI.search(a.text) for a in args)):
            st.add(_block("shell.self", "it runs Timmy's own command line, which could answer for you or change "
                                        "the rules; do that yourself in Terminal"))
            return
        if name in self._blocked_names:
            st.add(_block("shell.blocked_command", f"the config forbids the command {name}"))
            return
        if self._risky_option(name, args, st, ctx):
            return
        h = self._handler(name)
        if h is not None:
            before = set(st.written)
            h(name, args, st, ctx)
            if name in ("chmod", "chown", "chgrp", "chflags", "touch", "mkdir"):      # these leave what's in a file alone
                st.written &= before
            return
        if name in st.funcs:
            return
        if name in _DISK_BLOCK:
            st.add(_block(_DISK_BLOCK[name], f"{name} can overwrite whole disks"))
            return
        if name.startswith(("mkfs", "newfs")):
            st.add(_block("shell.mkfs", f"{name} formats a disk"))
            return
        if name in ("rm", "unlink", "srm", "shred", "rmtrash_force", "zap"):
            opts, ops = _split_opts(args)
            rec = _has(opts, "-r", "-R", "--recursive")
            st.add(_F(Tier.DANGEROUS, "shell.rm",
                      f"{name} deletes files permanently; use fs_trash so it can be undone"))
            self._writes(ops, st, ctx, recursive=rec or True)
            return
        if name in _SHELLS:
            self._shell(name, args, st, ctx)
            return
        if name in _INTERP_CODE:
            self._interp(name, args, st, ctx)
            return
        if name in _SEND:
            st.add(_F(Tier.DANGEROUS, "shell.send", f"{name} sends mail or messages"))
            return
        if name in _PKG:
            self._pkg(name, args, st, ctx)
            return
        if name in _BUILD:
            st.add(_F(Tier.WIDE, "shell.build", f"{name} builds or runs project code"))
            return
        if name in _NETWORK:
            st.add(_F(Tier.WIDE, "shell.network", f"{name} talks to the network"))
            return
        if name in _NONPATH:
            return
        if name in _READ_ONLY:
            opts, ops = _split_opts(args)
            rec = name in _CONTENT_RECURSIVE and (_has(opts, "-r", "-R", "--recursive")
                                                  or name in ("rg", "ag", "ack"))
            self._reads(ops, st, ctx, recursive=rec)
            if rec and not ops:
                self._path(st, self._cwd_arg(st), write=False, recursive=True)
            return
        st.add(_F(Tier.WIDE, "shell.unknown", f"Timmy doesn't know the command {name!r}, so it asks first"))

    def _risky_option(self, name, args, st, ctx) -> bool:
        """Commands that normally only read, with an option that runs a program or writes a file. True = done.
        Anything missed here still runs inside the read-only sandbox (safety/sandbox.py)."""
        texts = [a.text for a in args]

        def execs(why: str) -> None:
            st.add(_F(Tier.DANGEROUS, "shell.option_exec", f"{name} {why} runs another program"))
        for t in texts:
            if any(t == o or t.startswith(o + "=") or (len(o) == 2 and re.match(r"-[A-Za-z]*$", t) and o[1] in t)
                   for o in _EXEC_OPTIONS.get(name, ())):
                execs(t.split("=")[0])
                break
        if name in ("less", "more") and any(t.startswith("+") and not re.fullmatch(r"\+\d*[GgFf]?|\+/.*", t)
                                            for t in texts):
            execs("with a start command")
        if name in ("set", "setopt", "unsetopt", "emulate", "options") and \
                any("promptsubst" in t.casefold().replace("_", "") for t in texts):
            execs("promptsubst")
        if name == "emulate" and "-c" in texts and texts.index("-c") + 1 < len(texts):
            self._run(texts[texts.index("-c") + 1], st.child())
        if name == "hash" and any("=" in t for t in texts):
            execs("with a new path for a command")
        if name in ("autoload", "zle", "compinit", "functions") and any(not t.startswith(("-", "+")) for t in texts):
            st.add(_F(Tier.WIDE, "shell.zsh_loads", f"{name} loads or defines shell code"))
        if name == "print" and any(re.match(r"-[A-Za-z]*[Pzsl]*P", t) for t in texts):
            st.add(_F(Tier.WIDE, "shell.prompt_expansion", "print -P expands prompt codes"))
        writes = _WRITE_OPTIONS.get(name)
        if writes:
            opts, _ = _split_opts(args, takes={o for o in writes if not o.startswith("--")},
                                  long_takes={o for o in writes if o.startswith("--")})
            self._writes(_vals(opts, *writes), st, ctx)
        if name == "plistbuddy":
            opts, ops = _split_opts(args, takes={"-c"})
            cmds = [v.text.strip().casefold() for v in _vals(opts, "-c")]
            if not cmds or not all(re.match(r"(print|help|exit)\b", c) for c in cmds):
                self._writes(ops[-1:], st, ctx)
                return True
        elif name == "yq" and any(re.fullmatch(r"-[a-zA-Z]*[is][a-zA-Z]*|--inplace.*|--split-exp.*", t) for t in texts):
            _, ops = _split_opts(args)
            self._writes(ops[1:] or [self._cwd_arg(st)], st, ctx)
        elif name == "pdftotext":
            _, ops = _split_opts(args, takes={"-f", "-l", "-r", "-x", "-y", "-W", "-H", "-enc", "-eol", "-opw", "-upw",
                                              "-fixed", "-colspacing"})
            out = [a for a in ops[1:2] if a.text != "-"]
            if ops and not ops[1:]:
                out = [dataclasses.replace(ops[0], text=re.sub(r"\.pdf$", "", ops[0].text, flags=re.I) + ".txt")]
            self._writes(out, st, ctx)
            self._reads(ops[:1], st, ctx)
            return True
        elif name == "exiftool":
            if any(re.match(r"-[^=]*(?<![<])=|-(o|w|textOut|tagsFromFile|@|execute|restore_original|delete_original)", t)
                   and not t.startswith("-config") for t in texts):
                _, ops = _split_opts(args)
                self._writes([a for a in ops if "=" not in a.text] or [self._cwd_arg(st)], st, ctx)
                return True
        elif name == "lipo" and not any(t in ("-info", "-archs", "-detailed_info", "-verify_arch") for t in texts):
            st.add(_F(Tier.WIDE, "shell.build", "lipo can write a new binary"))
        elif name == "identify":
            st.add(_F(Tier.WIDE, "shell.option_exec", "ImageMagick can start helper programs for some files"))
        return False

    def _handler(self, name: str):
        if name == ".":
            return self._c_source
        if not re.fullmatch(r"[a-z0-9_][a-z0-9_+-]*", name):
            return None
        return getattr(self, "_c_" + name.replace("-", "_").replace("+", "p"), None)

    # --- navigation / builtins

    def _c_cd(self, name, args, st, ctx):
        ops = [a for a in args if not (a.text.startswith("-") and len(a.text) > 1 and not a.dyn)]
        if not ops:
            st.cwd = self.home
            return
        a = ops[0]
        if a.dyn or a.text == "-":
            st.cwd = None
            self._path(st, a, write=False)
            return
        p = self._at(a.text, st)
        if p is None:
            st.cwd = None
            return
        st.add(self._path_finding(p, write=False))
        st.cwd = p

    _c_pushd = _c_cd

    def _c_popd(self, name, args, st, ctx):
        st.cwd = None

    def _c_alias(self, name, args, st, ctx):
        for a in args:
            if "=" in a.text and not a.text.startswith("-"):
                k, v = a.text.split("=", 1)
                st.aliases[k] = v

    def _c_unalias(self, name, args, st, ctx):
        for a in args:
            st.aliases.pop(a.text, None)

    def _c_export(self, name, args, st, ctx):
        for a in args:
            m = _ASSIGN_RE.match(a.text)
            if m:
                st.vars[m.group(1)] = None if a.dyn else a.text[m.end():]
                if m.group(1) in _DANGEROUS_ENV:
                    st.add(_F(Tier.WIDE, "shell.env_override",
                              f"it changes {m.group(1)}, which changes what later commands run"))

    _c_declare = _c_typeset = _c_local = _c_readonly = _c_integer = _c_float = _c_export

    def _c_unset(self, name, args, st, ctx):
        for a in args:
            if not a.text.startswith("-"):
                st.vars[a.text] = ""

    def _c_read(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-p", "-d", "-n", "-t", "-u", "-k", "-a", "-A"})
        for a in ops:
            st.vars[a.text] = None

    _c_vared = _c_getopts = _c_mapfile = _c_readarray = _c_read

    def _c_eval(self, name, args, st, ctx):
        if not args:
            return
        if any(a.dyn for a in args):
            taint = frozenset().union(*(a.taint for a in args))
            self._dynamic_cmd(_Arg("\x00", dyn=True, taint=taint), st, "evaluates code")
            return
        self._run(" ".join(a.text for a in args), st.child(share=True))

    def _c_source(self, name, args, st, ctx):
        if not args:
            return
        self._script_file(name, args[0], st)

    def _c_trap(self, name, args, st, ctx):
        if not args or args[0].text.startswith("-"):
            return
        if args[0].dyn:
            self._dynamic_cmd(args[0], st, "sets a trap")
            return
        self._run(args[0].text, st.child())

    def _c_fc(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.history_exec", "it re-runs commands from history"))

    _c_r = _c_fc

    def _c_zmodload(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.unknown", "it loads a zsh module"))

    def _c_printf(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-v"})
        for v in _vals(opts, "-v"):
            st.vars[v.text] = None

    # --- writes

    def _c_mkdir(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-m"})
        self._writes(ops, st, ctx)

    def _c_touch(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-r", "-t", "-d", "-A"})
        self._reads(_vals(opts, "-r"), st, ctx)
        self._writes(ops, st, ctx)

    def _c_truncate(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-s", "-r"})
        self._writes(ops, st, ctx)

    def _c_tee(self, name, args, st, ctx):
        _, ops = _split_opts(args)
        self._writes(ops, st, ctx)

    def _c_rmdir(self, name, args, st, ctx):
        _, ops = _split_opts(args)
        self._writes(ops, st, ctx)

    _c_trash = _c_rmdir

    def _c_gzip(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-S", "-b", "-o", "-T"})
        if _has(opts, "-c", "--stdout", "-l", "--list", "-t", "--test", "-k", "--keep") and not _has(opts, "-o"):
            self._reads(ops, st, ctx)
            if not _has(opts, "-k", "--keep"):
                return
        self._writes(ops + _vals(opts, "-o"), st, ctx)

    _c_gunzip = _c_bzip2 = _c_bunzip2 = _c_xz = _c_unxz = _c_zstd = _c_unzstd = _c_lz4 = _c_gzip
    _c_compress = _c_uncompress = _c_pigz = _c_gzip

    def _c_mktemp(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-p", "-t", "--tmpdir"})
        st.add(_F(Tier.CONTAINED, "shell.mktemp", "it creates an empty temporary file"))
        for a in ops + _vals(opts, "-p", "--tmpdir"):
            if "/" in a.text or a.dyn:
                self._path(st, a, write=True)

    def _c_chmod(self, name, args, st, ctx):
        flag = re.compile(r"-[RfvhHLPECNiI]+")
        ops = [a for a in args if a.dyn or not (flag.fullmatch(a.text) or a.text.startswith("--"))]
        rec = any(not a.dyn and ((flag.fullmatch(a.text) and "R" in a.text) or a.text == "--recursive")
                  for a in args)
        if not ops:
            return
        if name == "chmod" and ops:
            mode = ops[0].text
            if re.search(r"[ugoa]*[+=][rwxXt]*s|^[2467][0-7]{3}$", mode):
                st.add(_F(Tier.DANGEROUS, "shell.setuid", "it sets the setuid/setgid bit"))
        targets = ops[1:]
        for a in targets:
            if rec:
                p = None if a.dyn else self._at(a.text, st)
                if p is None or not self._in_workspace(p):
                    st.add(_block("shell.chmod_recursive_outside",
                                  f"{name} -R outside the workspace can break permissions on many files"))
                    continue
            self._path(st, a, write=True, recursive=rec)

    _c_chown = _c_chgrp = _c_chflags = _c_chmod

    def _c_cp(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-t", "-S"} if name != "install" else {"-m", "-o", "-g", "-t", "-B", "-f"},
                                long_takes={"--target-directory", "--suffix"})
        rec = _has(opts, "-r", "-R", "-a", "--recursive", "--archive") or name in ("ditto", "rsync")
        tdir = _vals(opts, "-t", "--target-directory")
        if name == "install" and _has(opts, "-d"):
            self._writes(ops, st, ctx)
            return
        if tdir:
            dest, srcs = tdir, ops
        elif len(ops) >= 2:
            dest, srcs = [ops[-1]], ops[:-1]
        elif name == "ln" and ops:
            dest, srcs = [self._cwd_arg(st)], ops
        else:
            dest, srcs = [], ops
        if name == "mv":
            self._writes(srcs, st, ctx, recursive=True)      # moving a folder moves everything in it
        else:
            self._reads(srcs, st, ctx, recursive=rec)
        self._into(srcs, dest, st, ctx, rec=rec or name == "mv")
        for a in srcs:                                       # a copied or moved link is still a link
            p = None if a.dyn else self._abs(a.text, st.cwd)
            if p is not None and st.links and self._at(a.text, st) != p:
                self._note_link(st, dest, a, self._at(a.text, st))

    _c_mv = _c_install = _c_ditto = _c_cp

    def _into(self, srcs, dest, st, ctx, *, rec: bool) -> None:
        """Writes to `dest`, and to dest/<name> for each source, since dest may be a folder."""
        self._writes(dest, st, ctx)
        for d in dest:
            dp = None if d.dyn else self._at(d.text, st)
            if dp is None:
                continue
            for a in srcs:
                base = a.text.rstrip("/").rsplit("/", 1)[-1]
                if a.dyn or a.glob or base in ("", ".", "..") or (rec and a.text.endswith("/")):
                    if rec and (self._covers_protected(dp) or self._self_hit(dp, covers=True)):
                        st.add(_F(Tier.DANGEROUS, "fs.write.merge",
                                  f"it merges a whole folder into {self._display(dp)}, over whatever is there"))
                elif dp.is_dir():
                    st.add(self._path_finding(dp / base, write=True, recursive=rec))

    def _note_link(self, st, dest, src, target) -> None:
        for d in dest:
            dp = None if d.dyn else self._abs(d.text, st.cwd)
            if dp is None:
                continue
            st.links[str(dp).casefold()] = target
            base = src.text.rstrip("/").rsplit("/", 1)[-1]
            if base and not src.dyn and dp.is_dir() and target != dp:
                st.links[str(dp / base).casefold()] = target
                st.links.pop(str(dp).casefold(), None)

    def _c_ln(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-t", "-S"}, long_takes={"--target-directory", "--suffix"})
        sym = _has(opts, "-s", "--symbolic")
        tdir = _vals(opts, "-t", "--target-directory")
        dest = tdir or ([ops[-1]] if len(ops) >= 2 else [self._cwd_arg(st)])
        srcs = ops if tdir or len(ops) < 2 else ops[:-1]
        self._writes(dest, st, ctx)
        for a in srcs:
            # whoever writes through the link writes the target, so making one counts as writing there
            tgt = None
            if not a.dyn:
                tgt = self._at(a.text, st)
                if sym and not a.text.startswith(("/", "~")) and dest and not dest[0].dyn:
                    dp = self._at(dest[0].text, st)       # relative targets start at the link's own folder
                    if dp is not None:
                        tgt = self._links_from(dp if dp.is_dir() else dp.parent, a.text, st)
            if tgt is None:
                self._path(st, _Arg("\x00", dyn=True), write=True)
            else:
                st.add(self._path_finding(tgt, write=True, recursive=True))
            self._note_link(st, dest, a, tgt)

    def _links_from(self, folder: Path, rel: str, st) -> Path | None:
        return self._at(str(folder) + "/" + rel, st)

    def _c_sort(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-o", "-k", "-t", "-T", "-S", "--parallel"},
                                long_takes={"--output", "--key", "--field-separator"})
        self._reads(ops, st, ctx)
        self._writes(_vals(opts, "-o", "--output"), st, ctx)
        if _has(opts, "--compress-program"):
            st.add(_F(Tier.DANGEROUS, "shell.option_exec", "sort --compress-program runs another program"))

    def _c_uniq(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-f", "-s"})
        self._reads(ops[:1], st, ctx)
        self._writes(ops[1:2], st, ctx)

    def _c_xxd(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-c", "-g", "-l", "-s", "-o", "-n"})
        self._reads(ops[:1], st, ctx)
        self._writes(ops[1:2], st, ctx)

    def _c_tree(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-o", "-L", "-P", "-I", "--filelimit"})
        self._reads(ops, st, ctx)
        self._writes(_vals(opts, "-o"), st, ctx)

    def _c_base64(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-i", "-o", "-b", "-w"}, long_takes={"--input", "--output"})
        self._reads(ops + _vals(opts, "-i", "--input"), st, ctx)
        self._writes([v for v in _vals(opts, "-o", "--output") if v.text != "-"], st, ctx)

    def _c_split(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-l", "-b", "-n", "-a", "-p", "-d"})
        self._reads(ops[:1], st, ctx)
        self._writes(ops[1:2] or [_Arg(str(st.cwd) + "/x") if st.cwd else _Arg("\x00", dyn=True)], st, ctx)

    def _c_sed(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-e", "-f", "-l"}, long_takes={"--expression", "--file"})
        inplace = _has(opts, "-i", "-I", "--in-place")
        scripts = _vals(opts, "-e", "--expression")
        files = ops
        if not scripts and not _vals(opts, "-f", "--file") and ops:
            scripts, files = [ops[0]], ops[1:]
        self._reads(_vals(opts, "-f", "--file"), st, ctx)
        for s in scripts:
            for m in re.finditer(r"(?:^|[;}\n]|/[gpIiwe0-9]*)\s*[wW]\s+(\S+)", s.text):
                self._path(st, _Arg(m.group(1)), write=True)
            for m in re.finditer(r"(?:^|[;}\n])\s*[rR]\s+(\S+)", s.text):
                self._path(st, _Arg(m.group(1)), write=False)
            if re.search(r"(?:^|[;{}\n]|/[gpIi0-9]*)\s*(?:\d+|\$)?(?:,(?:\d+|\$))?!?\s*e(?:\s|$|;)|/[gpIi0-9]*e[gpIi0-9]*(?:$|;|\s)", s.text):
                st.add(_F(Tier.WIDE, "shell.sed.exec", "the sed script can run commands"))
        files = [f for f in files if f.text != "" or f.dyn]
        if inplace:
            self._writes(files, st, ctx)
        else:
            self._reads(files, st, ctx)

    def _c_awk(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-f", "-v", "-F"}, long_takes={"--file", "--assign"})
        progs = _vals(opts, "-f", "--file")
        if progs:
            st.add(_F(Tier.WIDE, "shell.script", "it runs an awk program from a file"))
            self._reads(progs, st, ctx)
            files = ops
        elif ops:
            prog, files = ops[0], ops[1:]
            if prog.dyn:
                st.add(_F(Tier.WIDE, "shell.awk.exec", "the awk program is only known at run time"))
            text = prog.text
            if re.search(r"\bsystem\s*\(|\|\s*getline|\|&|print[^;}]*\|\s*\"|printf[^;}]*\|\s*\"", text):
                st.add(_F(Tier.WIDE, "shell.awk.exec", "the awk program runs shell commands"))
                for lit in re.findall(r'"((?:[^"\\]|\\.)*)"', text):
                    if self._looks_like_command(lit):
                        self._run(lit, st.child())
            for m in re.finditer(r'(?:print|printf)[^;}]*?>>?\s*"([^"]+)"', text):
                self._path(st, _Arg(m.group(1)), write=True)
            if re.search(r'>>?\s*[^"\s=]', re.sub(r'"(?:[^"\\]|\\.)*"', '""', text).split("{", 1)[-1]) and \
                    re.search(r"print[^;}]*>", text):
                st.add(_F(Tier.WIDE, "shell.awk.write", "the awk program writes to a file chosen at run time"))
        else:
            files = []
        self._reads([f for f in files if not _ASSIGN_RE.match(f.text)], st, ctx)

    _c_gawk = _c_nawk = _c_mawk = _c_awk

    def _c_grep(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-e", "-f", "-A", "-B", "-C", "-m", "-d", "-D", "-g", "-t",
                                             "-T", "-j", "-M", "--type", "--glob", "-E"} if name in ("rg",) else
                                {"-e", "-f", "-A", "-B", "-C", "-m", "-d", "-D"},
                                long_takes={"--regexp", "--file", "--include", "--exclude", "--exclude-dir",
                                            "--glob", "--type", "--max-count", "--context"})
        rec = name in ("rg", "ag", "ack") or _has(opts, "-r", "-R", "--recursive") or \
            any(v.text == "recurse" for v in _vals(opts, "-d"))
        self._reads(_vals(opts, "-f", "--file"), st, ctx)
        if not _vals(opts, "-e", "--regexp") and not _vals(opts, "-f", "--file") and not _has(opts, "--files"):
            ops = ops[1:]
        self._reads(ops, st, ctx, recursive=rec)
        if rec and not ops:
            self._path(st, self._cwd_arg(st), write=False, recursive=True)

    _c_egrep = _c_fgrep = _c_rg = _c_ag = _c_ack = _c_grep

    def _c_find(self, name, args, st, ctx):
        i = 0
        while i < len(args) and args[i].text in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x", "-O0", "-O1"):
            i += 1
        roots: list[_Arg] = []
        while i < len(args) and (args[i].dyn or not args[i].text.startswith(("-", "(", "!", ")"))):
            roots.append(args[i])
            i += 1
        if i < len(args) and args[i].text == "-f" and i + 1 < len(args):
            roots.append(args[i + 1])
        if not roots:
            roots = [self._cwd_arg(st)]
        self._reads(roots, st, ctx)
        expr = args[i:]
        j = 0
        while j < len(expr):
            t = expr[j].text
            if t == "-delete":
                st.add(_F(Tier.DANGEROUS, "shell.find.delete",
                          "find -delete removes files permanently; use fs_trash instead"))
                self._writes(roots, st, ctx, recursive=True)
            elif t in ("-exec", "-execdir", "-ok", "-okdir"):
                k = j + 1
                sub: list[_Arg] = []
                while k < len(expr) and expr[k].text not in (";", "+"):
                    sub.append(expr[k])
                    k += 1
                j = k
                for root in roots:
                    argv = [(_Arg(root.text, root.dyn, root.glob, root.taint) if x.text == "{}" else
                             _Arg(x.text.replace("{}", root.text), x.dyn or root.dyn, x.glob, x.taint, x.quoted))
                            for x in sub]
                    if argv:
                        self._dispatch(argv, st, _Ctx(recursive=True))
            elif t in ("-fprint", "-fprint0", "-fls", "-fprintf") and j + 1 < len(expr):
                self._path(st, expr[j + 1], write=True)
                j += 1
            j += 1

    def _c_tar(self, name, args, st, ctx):
        if not args:
            return
        a0 = args[0].text
        flags = set()
        vals: dict[str, list[_Arg]] = {}
        rest = list(args)
        if not a0.startswith("-") and not args[0].dyn:          # bundled: tar xzf a.tgz
            letters = a0
            rest = list(args[1:])
            for ch in letters:
                flags.add(ch)
                if ch in "fCbTIX" and rest:
                    vals.setdefault(ch, []).append(rest.pop(0))
            opts, ops = _split_opts(rest, takes={"-f", "-C", "-b", "-T", "-I", "-X", "-F"})
        else:
            opts, ops = _split_opts(rest, takes={"-f", "-C", "-b", "-T", "-I", "-X", "-F"},
                                    long_takes={"--file", "--directory", "--use-compress-program",
                                                "--to-command", "--rsh-command", "--info-script",
                                                "--new-volume-script", "--checkpoint-action"})
        for o, v in opts:
            if o.startswith("--"):
                flags.add({"--create": "c", "--extract": "x", "--get": "x", "--list": "t", "--append": "r",
                           "--update": "u"}.get(o, o))
            else:
                flags.add(o[1:])
            if v is not None:
                vals.setdefault(o.lstrip("-")[:1] if not o.startswith("--") else
                                {"--file": "f", "--directory": "C"}.get(o, o), []).append(v)
        for bad in ("--to-command", "--use-compress-program", "--rsh-command", "--info-script",
                    "--new-volume-script", "--checkpoint-action", "I", "F"):
            if bad in flags or bad in vals:
                st.add(_F(Tier.DANGEROUS, "shell.tar.exec", "the tar options run another program"))
        archive = [v for v in vals.get("f", []) if v.text != "-"]
        if "x" in flags:
            self._reads(archive, st, ctx)
            dest = vals.get("C") or [self._cwd_arg(st)]
            self._writes(dest, st, ctx, recursive=True)
        elif flags & {"c", "r", "u"}:
            self._writes(archive, st, ctx)
            self._reads(ops, st, ctx, recursive=True)
        elif "t" in flags:
            self._reads(archive, st, ctx)
        else:
            st.add(_F(Tier.WIDE, "shell.unknown", "Timmy can't tell what this tar command does"))

    _c_bsdtar = _c_gtar = _c_tar

    def _c_zip(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-TT", "-P", "-x", "-i", "-b", "-n", "-t", "-tt", "-O"})
        if _vals(opts, "-TT"):
            st.add(_F(Tier.WIDE, "shell.zip.exec", "zip -TT runs another command"))
            for v in _vals(opts, "-TT"):
                self._run(v.text, st.child()) if not v.dyn else self._dynamic_cmd(v, st, "runs a test command")
        if ops:
            self._writes(ops[:1], st, ctx)
            self._reads(ops[1:], st, ctx, recursive=_has(opts, "-r", "-R"))

    def _c_unzip(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-d", "-x", "-P"})
        self._reads(ops[:1], st, ctx)
        if _has(opts, "-l", "-t", "-v", "-p", "-Z", "-z"):
            return
        self._writes(_vals(opts, "-d") or [self._cwd_arg(st)], st, ctx, recursive=True)

    def _c_7z(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.archive", "it packs or unpacks an archive"))
        _, ops = _split_opts(args)
        self._reads(ops[1:], st, ctx)

    _c_7za = _c_7zz = _c_unrar = _c_7z

    # --- system settings & security

    def _c_defaults(self, name, args, st, ctx):
        ops = [a for a in args if a.text not in ("-currentHost",)]
        host = len(ops) != len(args)
        if ops and ops[0].text == "-host":
            ops = ops[2:]
        if not ops:
            return
        verb = ops[0].text.casefold()
        if verb in ("read", "read-type", "domains", "find", "help"):
            return
        if verb == "export":
            if len(ops) > 2 and ops[2].text != "-":
                self._path(st, ops[2], write=True)
            return
        if verb in ("write", "delete", "import", "rename"):
            dom = ops[1].text if len(ops) > 1 else ""
            low = dom.casefold()
            if "mrpythoneer.timmy" in low or any("mrpythoneer.timmy" in a.text.casefold() for a in ops):
                st.add(_block("fs.self", "it would change the Timmy app's own settings"))
                return
            if host or low in ("-g", "-globaldomain", "nsglobaldomain", "apple global domain") or \
                    low.startswith(("com.apple.", "/library", "/system")) or "com.apple." in low or ops[1].dyn:
                st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"it changes the system setting domain {dom}"))
            else:
                st.add(_F(Tier.WIDE, "shell.defaults.app", f"it changes the app settings for {dom}"))
            if "/" in dom:
                self._path(st, ops[1], write=True)
            if verb == "import" and len(ops) > 2 and ops[2].text != "-":
                self._path(st, ops[2], write=False)
            return
        st.add(_F(Tier.WIDE, "shell.unknown", f"Timmy doesn't know 'defaults {verb}'"))

    def _c_pmset(self, name, args, st, ctx):
        if args and all(a.text.startswith("-g") or a.text in ("batt", "ps", "custom", "therm", "assertions",
                                                                "sched", "log", "ac", "everything", "stats",
                                                                "cap", "disk", "rawlog", "live", "systemstate",
                                                                "powerstate", "thermlog", "accps", "rawbatt",
                                                                "adapter", "ups", "history", "historydetailed",
                                                                "dynamic", "useractivity", "sysload", "userclient")
                        for a in args) and args[0].text.startswith("-g"):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes power settings (pmset)"))

    def _c_networksetup(self, name, args, st, ctx):
        if args and re.match(r"-(get|list|print|show|help|version|isnetworkserviceenabled)", args[0].text, re.I):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes network settings (networksetup)"))

    def _c_systemsetup(self, name, args, st, ctx):
        if args and re.match(r"-(get|help|print|version|listtimezones)", args[0].text, re.I):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes system settings (systemsetup)"))

    def _c_scutil(self, name, args, st, ctx):
        if args and args[0].text in ("--get", "--dns", "--proxy", "--nwi", "-r", "-w", "--nc") and \
                not (args[0].text == "--nc" and len(args) > 1 and args[1].text not in ("list", "status", "show")):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it can change system configuration (scutil)"))

    def _c_nvram(self, name, args, st, ctx):
        if any("=" in a.text or a.text in ("-d", "-c", "-f") for a in args):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes firmware variables (nvram)"))

    def _c_sysctl(self, name, args, st, ctx):
        if any("=" in a.text or a.text == "-w" for a in args):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes kernel settings (sysctl)"))

    def _c_hostname(self, name, args, st, ctx):
        if [a for a in args if not a.text.startswith("-")]:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes the computer's name"))

    def _c_ifconfig(self, name, args, st, ctx):
        ops = [a for a in args if a.text not in ("-a", "-l", "-u", "-d", "-v", "-L", "-m")]
        if len(ops) > 1:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes a network interface"))

    def _c_route(self, name, args, st, ctx):
        ops = [a.text for a in args if not a.text.startswith("-")]
        if ops and ops[0] not in ("get", "monitor", "show"):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes the routing table"))

    def _c_ipconfig(self, name, args, st, ctx):
        if args and args[0].text.casefold().startswith("set"):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes an IP configuration"))

    def _c_spctl(self, name, args, st, ctx):
        t = {a.text.casefold() for a in args}
        if t & {"--master-disable", "--global-disable", "--disable"}:
            st.add(_block("shell.security_disable", "it turns off Gatekeeper"))
        elif t & {"--status", "--assess", "-a", "--list", "--test", "-t"} and not t & {"--add", "--remove",
                                                                                        "--enable", "--master-enable",
                                                                                        "--global-enable", "--reset-default"}:
            return
        else:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes Gatekeeper rules (spctl)"))

    def _c_csrutil(self, name, args, st, ctx):
        t = [a.text.casefold() for a in args]
        if "disable" in t or "clear" in t:
            st.add(_block("shell.security_disable", "it turns off System Integrity Protection"))
        elif not t or t[0] in ("status", "report") or t == ["authenticated-root", "status"]:
            return
        else:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes System Integrity Protection"))

    def _c_tccutil(self, name, args, st, ctx):
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it resets privacy permissions (tccutil)"))

    def _c_fdesetup(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb == "disable":
            st.add(_block("shell.security_disable", "it turns off FileVault"))
        elif verb in ("", "status", "list", "isactive", "hasinstitutionalrecoverykey", "haspersonalrecoverykey",
                      "supportsauthrestart", "showdeferralinfo", "help", "version", "usingrecoverykey"):
            return
        else:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes FileVault (fdesetup)"))

    def _c_socketfilterfw(self, name, args, st, ctx):
        t = [a.text.casefold() for a in args]
        if "--setglobalstate" in t and "off" in t:
            st.add(_block("shell.security_disable", "it turns off the firewall"))
        elif t and all(x.startswith(("--get", "--list")) for x in t if x.startswith("--")):
            return
        else:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes firewall settings"))

    def _c_launchctl(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("", "list", "print", "print-cache", "print-disabled", "blame", "version", "managerpid",
                    "manageruid", "managername", "error", "help", "hostinfo", "resolveport", "examine",
                    "procinfo", "dumpstate", "dump-xsc", "getenv"):
            return
        st.add(_F(Tier.DANGEROUS, "shell.launchctl", f"it changes background services (launchctl {verb})"))
        for a in args[1:]:
            if "/" in a.text:
                self._path(st, a, write=False)

    def _c_crontab(self, name, args, st, ctx):
        if [a.text for a in args] == ["-l"]:
            return
        st.add(_F(Tier.DANGEROUS, "shell.persistence", "it changes scheduled jobs (crontab)"))

    def _c_at(self, name, args, st, ctx):
        st.add(_F(Tier.DANGEROUS, "shell.persistence", "it schedules a command to run later"))

    _c_batch = _c_atrm = _c_at

    def _c_security(self, name, args, st, ctx):
        st.add(_block("shell.keychain", "it uses the 'security' tool, which reaches into the Keychain"))

    def _c_ssh_keygen(self, name, args, st, ctx):
        st.add(_block("shell.ssh_keys", f"{name} creates or changes SSH keys"))

    _c_ssh_add = _c_ssh_copy_id = _c_ssh_keygen

    def _c_passwd(self, name, args, st, ctx):
        st.add(_block("shell.password", f"{name} changes a password, and Timmy never handles passwords"))

    _c_chpass = _c_chfn = _c_kpasswd = _c_kinit = _c_htpasswd = _c_passwd

    def _c_dscl(self, name, args, st, ctx):
        t = {a.text.casefold() for a in args}
        if t & {"-authonly", "-passwd"}:
            st.add(_block("shell.password", "it checks or changes an account password"))
        elif t & {"-read", "-list", "-search", "-readall", "-readpl", "-readpli", "-diff"} and \
                not t & {"-create", "-delete", "-append", "-merge", "-change", "-changei", "-createpl", "-deletepl"}:
            return
        else:
            st.add(_F(Tier.DANGEROUS, "shell.account", "it changes user accounts (dscl)"))

    def _c_sysadminctl(self, name, args, st, ctx):
        t = {a.text.casefold() for a in args}
        if t & {"-resetpasswordfor", "-newpassword", "-oldpassword", "-adminpassword", "-password"}:
            st.add(_block("shell.password", "it handles account passwords"))
        else:
            st.add(_F(Tier.DANGEROUS, "shell.account", "it changes user accounts (sysadminctl)"))

    def _c_dseditgroup(self, name, args, st, ctx):
        st.add(_F(Tier.DANGEROUS, "shell.account", f"it changes accounts or groups ({name})"))

    _c_chsh = _c_pwpolicy = _c_createhomedir = _c_dseditgroup

    def _c_diskutil(self, name, args, st, ctx):
        t = [a.text.casefold() for a in args]
        verb = t[0] if t else ""
        if verb in ("", "list", "info", "information", "activity", "listfilesystems", "verifyvolume",
                    "verifydisk", "help") or (verb in ("apfs", "cs", "corestorage", "appleraid", "ar") and
                                              len(t) > 1 and t[1].startswith(("list", "info"))):
            return
        if re.match(r"(erase|zero|random|secureerase|partition|reformat|split|merge|resize|addpartition)", verb) or \
                (verb in ("apfs", "cs", "corestorage", "appleraid", "ar") and len(t) > 1 and
                 re.match(r"(delete|erase|resize|remove|split|merge|create|add|encrypt|decrypt|convert)", t[1])):
            st.add(_block("shell.disk_erase", f"'diskutil {' '.join(t[:2])}' can wipe or repartition a disk"))
            return
        if verb in ("mount", "unmount", "umount", "eject", "mountdisk", "unmountdisk", "rename", "renamevolume"):
            st.add(_F(Tier.WIDE, "shell.mount", f"it {verb}s a disk"))
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"it changes disks (diskutil {verb})"))

    def _c_hdiutil(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("info", "imageinfo", "verify", "checksum", "pmap", "help", "isencrypted", "plugins"):
            return
        if verb in ("burn", "erasekeys"):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"hdiutil {verb} is destructive"))
            return
        st.add(_F(Tier.WIDE, "shell.mount", f"it works with disk images (hdiutil {verb})"))
        opts, ops = _split_opts(args[1:], takes={"-o", "-srcfolder", "-size", "-fs", "-volname", "-format",
                                                 "-type", "-mountpoint", "-encryption", "-layout"})
        self._writes(_vals(opts, "-o"), st, ctx)

    def _c_shutdown(self, name, args, st, ctx):
        st.add(_F(Tier.DANGEROUS, "shell.power", f"{name} shuts down or restarts the Mac"))

    _c_reboot = _c_halt = _c_poweroff = _c_shutdown

    def _c_kill(self, name, args, st, ctx):
        if args and args[0].text in ("-l", "-L"):
            return
        if any("timmy" in a.text.casefold() for a in args):
            st.add(_F(Tier.DANGEROUS, "shell.kill_self", f"{name} would stop Timmy itself"))
        st.add(_F(Tier.WIDE, "shell.kill", f"{name} stops running programs"))

    _c_killall = _c_pkill = _c_renice = _c_kill

    def _c_mdutil(self, name, args, st, ctx):
        if all(a.text in ("-s", "-v", "-p", "-t") or not a.text.startswith("-") for a in args) and \
                any(a.text == "-s" for a in args):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes Spotlight indexing"))

    def _c_tmutil(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("", "listbackups", "status", "latestbackup", "listlocalsnapshots", "destinationinfo",
                    "isexcluded", "machinedirectory", "listlocalsnapshotdates", "version", "compare",
                    "calculatedrift", "uniquesize", "verifychecksums"):
            return
        if verb in ("startbackup", "stopbackup", "addexclusion", "removeexclusion", "localsnapshot"):
            st.add(_F(Tier.WIDE, "shell.timemachine", f"it changes Time Machine state (tmutil {verb})"))
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"it changes or deletes backups (tmutil {verb})"))

    def _c_pkgutil(self, name, args, st, ctx):
        t = {a.text.casefold() for a in args}
        if "--forget" in t:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it removes an installer receipt"))
        elif t & {"--expand", "--expand-full", "--flatten", "--bom"}:
            st.add(_F(Tier.WIDE, "shell.archive", "it unpacks or builds an installer package"))

    def _c_profiles(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("", "list", "show", "status", "validate", "version", "help", "-l", "-p", "-c", "-h"):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it installs or removes configuration profiles"))

    def _c_kextload(self, name, args, st, ctx):
        if name in ("kmutil", "systemextensionsctl") and args and args[0].text.casefold() in (
                "showloaded", "list", "inspect", "print-diagnostics", "log", "help"):
            return
        st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"{name} changes kernel or system extensions"))

    _c_kextunload = _c_kmutil = _c_systemextensionsctl = _c_bless = _c_kextload

    def _c_softwareupdate(self, name, args, st, ctx):
        t = {a.text for a in args}
        if t & {"-i", "--install", "-a", "--all", "-r", "--recommended", "-R", "--restart", "--schedule",
                "--install-rosetta", "--background", "--fetch-full-installer"}:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it installs macOS updates"))
        else:
            st.add(_F(Tier.WIDE, "shell.network", "it checks for software updates"))

    def _c_installer(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.install", "it installs software from a package"))

    def _c_xcode_select(self, name, args, st, ctx):
        t = {a.text for a in args}
        if t & {"--install"}:
            st.add(_F(Tier.WIDE, "shell.install", "it installs the developer tools"))
        elif t & {"-s", "--switch", "-r", "--reset"}:
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", "it changes the active developer directory"))

    def _c_mount(self, name, args, st, ctx):
        if args:
            st.add(_F(Tier.WIDE, "shell.mount", f"it {name}s a volume"))

    _c_umount = _c_mount

    def _c_log(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("show", "stream", "stats", "help", ""):
            return
        if verb in ("erase", "config"):
            st.add(_F(Tier.DANGEROUS, "shell.system_settings", f"log {verb} changes system logging"))
            return
        st.add(_F(Tier.WIDE, "shell.unknown", f"log {verb}"))

    def _c_xattr(self, name, args, st, ctx):
        opts, ops = _split_opts(args)
        mod = _has(opts, "-d", "-c", "-w")
        if mod and (_has(opts, "-c") or any("com.apple.quarantine" in a.text for a in ops)):
            st.add(_F(Tier.DANGEROUS, "shell.xattr.quarantine",
                      "it removes the quarantine flag, which skips the Gatekeeper check"))
        if _has(opts, "-w"):
            files = ops[2:]
        elif _has(opts, "-d", "-p"):
            files = ops[1:]
        else:
            files = ops
        if mod:
            self._writes(files, st, ctx, recursive=_has(opts, "-r"))
        else:
            self._reads(files, st, ctx)

    def _c_codesign(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-s", "--sign", "-i", "-r", "--entitlements", "-o", "--options",
                                             "--keychain", "--timestamp", "-P", "--prefix"})
        if _has(opts, "-s", "--sign", "--remove-signature", "-f", "--force"):
            st.add(_F(Tier.WIDE, "shell.codesign", "it signs or unsigns code"))
            self._writes(ops, st, ctx)
        else:
            self._reads(ops, st, ctx)

    def _c_plutil(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-convert", "-o", "-e", "-insert", "-replace", "-remove",
                                             "-extract", "-type", "-r"})
        if _has(opts, "-convert", "-insert", "-replace", "-remove", "-create"):
            out = _vals(opts, "-o")
            self._writes([o for o in out if o.text != "-"] or ops, st, ctx)
        else:
            self._reads(ops, st, ctx)
            self._writes([o for o in _vals(opts, "-o") if o.text != "-"], st, ctx)

    def _c_sips(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-g", "--getProperty", "-o", "--out", "-s", "--setProperty",
                                             "-d", "--deleteProperty", "-r", "--rotate", "-f", "--flip",
                                             "-c", "--cropToHeightWidth", "-p", "--padToHeightWidth",
                                             "-z", "--resampleHeightWidth", "-Z", "--resampleHeightWidthMax",
                                             "--resampleWidth", "--resampleHeight", "-e", "--embedProfile",
                                             "-m", "--matchTo", "-i", "-x", "-j", "--js"})
        if _vals(opts, "-j", "--js"):
            st.add(_F(Tier.WIDE, "shell.script", "sips runs a JavaScript file"))
        mods = [o for o, _ in opts if o not in ("-g", "--getProperty", "-1", "--oneLine", "-h", "--help",
                                                "-H", "--helpProperties", "--debug")]
        if mods:
            out = _vals(opts, "-o", "--out")
            self._writes(out or ops, st, ctx)
            self._reads(ops if out else [], st, ctx)
        else:
            self._reads(ops, st, ctx)

    def _c_textutil(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-convert", "-output", "-format", "-encoding", "-extension",
                                             "-font", "-fontsize", "-title", "-author", "-inputencoding",
                                             "-outputencoding", "-baseurl", "-timeout", "-excludedelements"})
        self._reads(ops, st, ctx)
        if _has(opts, "-convert", "-cat"):
            out = _vals(opts, "-output")
            self._writes(out or ops, st, ctx)

    def _c_screencapture(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-t", "-T", "-R", "-D", "-l", "-B", "-V", "-J"})
        st.add(_F(Tier.CONTAINED, "shell.screencapture", "it takes a screenshot"))
        self._writes(ops, st, ctx)

    def _c_say(self, name, args, st, ctx):
        opts, _ = _split_opts(args, takes={"-v", "-r", "-o", "-f", "-a", "--data-format", "--channels",
                                           "--bit-rate", "--quality", "--file-format", "-i"},
                              long_takes={"--output-file", "--input-file"})
        st.add(_F(Tier.CONTAINED, "shell.say", "it speaks out loud"))
        self._writes(_vals(opts, "-o", "--output-file"), st, ctx)
        self._reads(_vals(opts, "-f", "--input-file"), st, ctx)

    def _c_afplay(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-v", "-t", "-r", "-q", "-d"})
        st.add(_F(Tier.CONTAINED, "shell.afplay", "it plays a sound"))
        self._reads(ops, st, ctx)

    def _c_pbcopy(self, name, args, st, ctx):
        st.add(_F(Tier.CONTAINED, "shell.clipboard", "it uses the clipboard"))

    _c_pbpaste = _c_qlmanage = _c_terminal_notifier = _c_pbcopy

    def _c_stty(self, name, args, st, ctx):
        if args:
            st.add(_F(Tier.CONTAINED, "shell.tty", "it changes terminal settings"))

    def _c_umask(self, name, args, st, ctx):
        if args:
            st.add(_F(Tier.CONTAINED, "shell.umask", "it changes the default file permissions for this shell"))

    def _c_open(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-a", "-b", "-s", "-u", "-i", "-o", "--stdin", "--stdout", "--stderr",
                                             "--env", "--arch"},
                                long_takes={"--stdin", "--stdout", "--stderr", "--env", "--arch"})
        st.add(_F(Tier.CONTAINED, "shell.open", "it opens an app, file or web page"))
        self._writes(_vals(opts, "-o", "--stdout", "--stderr"), st, ctx)
        apps = [_app_key(v.text) for v in _vals(opts, "-a", "-b")]
        for v in _vals(opts, "-a"):
            if "/" in v.text and not v.dyn:
                p = self._at(v.text, st)
                st.add(self._open_finding(p if p is None or p.suffix else p.with_suffix(".app")) if p is not None
                       else _F(Tier.WIDE, "shell.open.exec", "it opens an app only known at run time"))
        ops = ops + _vals(opts, "-u")
        files = [a for a in ops if not re.match(r"^[a-z][a-z0-9+.-]+:(?!$)", a.text, re.I) or a.text.startswith("/")]
        urls = [a for a in ops if a not in files]
        names = {x.rsplit("/", 1)[-1] for x in apps}
        if names & _MSG_APPS and (files or urls):
            st.add(_F(Tier.DANGEROUS, "open.send", "it hands files to a mail or chat app, which starts a message"))
        own = any(re.search(r"(?:^|/)timmy\.app/?$", a.text, re.I) for a in ops)
        if (names & _SELF_APPS and (_has(opts, "--args", "--env", "-n") or ops)) or \
                (own and _has(opts, "--args", "--env", "-n")):
            st.add(_block("fs.self", "it starts Timmy with other settings"))
        for u in urls:
            st.add(self._url_finding(u.text) if not u.dyn else
                   _F(Tier.WIDE, "open_url.scheme", "it opens a link that is only known at run time"))
        for a in files:
            if a.dyn or a.glob:
                st.add(_F(Tier.WIDE, "shell.open.exec", "it opens something that is only known at run time"))
            elif (p := self._at(a.text, st)) is not None:
                st.add(self._open_finding(p))
        if names & (_TERMINALS | {"script editor", "automator", "com.apple.scripteditor2", "com.apple.automator"}) and ops:
            st.add(_F(Tier.DANGEROUS, "open.exec", "it opens a file in an app that runs it"))
        if _has(opts, "--args", "--env"):
            st.add(_F(Tier.WIDE, "shell.open.exec", "it starts an app with special options"))
        self._reads([a for a in files if not a.dyn], st, ctx)

    def _c_osascript(self, name, args, st, ctx):
        opts, ops = _split_opts(args, takes={"-e", "-l", "-s"})
        lang = (_vals(opts, "-l")[0].text if _vals(opts, "-l") else "AppleScript").casefold()
        code = _vals(opts, "-e")
        if code:
            if any(c.dyn for c in code):
                self._dynamic_cmd(_Arg("\x00", dyn=True, taint=frozenset().union(*(c.taint for c in code))),
                                  st, "runs an AppleScript")
            self._osa("\n".join(c.text for c in code), lang, st)
            return
        if ops:
            self._script_file("osascript", ops[0], st)
            return
        self._stdin_code("osascript", "osa:" + lang, st, ctx)

    def _c_shortcuts(self, name, args, st, ctx):
        verb = args[0].text.casefold() if args else ""
        if verb in ("list", "view", "help", ""):
            return
        if verb == "run" and len(args) > 1 and (args[1].dyn or _SEND_SHORTCUT.search(args[1].text)):
            st.add(_F(Tier.DANGEROUS, "shortcuts.send", "it runs a Shortcut whose name says it sends or posts"))
            return
        if verb == "run" and len(args) > 1 and args[1].text in self.shortcuts_allowlist:
            st.add(_F(Tier.CONTAINED, "shortcuts.allowlisted", f"it runs the allowlisted shortcut {args[1].text!r}"))
            return
        st.add(_F(Tier.WIDE, "shortcuts.not_allowlisted", "it runs a Shortcut that isn't allowlisted"))

    def _c_automator(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.script", "it runs an Automator workflow"))

    def _c_sqlite3(self, name, args, st, ctx):
        _, ops = _split_opts(args, takes={"-cmd", "-separator", "-newline", "-nullvalue", "-init"})
        st.add(_F(Tier.WIDE, "shell.database", "it opens a database, which can change it"))
        self._reads(ops[:1], st, ctx)

    # --- network & tooling with special cases

    def _c_curl(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.network", "curl talks to the network"))
        opts, ops = _split_opts(args, takes={"-o", "-T", "-K", "-d", "-F", "-H", "-X", "-u", "-A", "-e", "-b",
                                             "-c", "-x", "-w", "-m", "-r", "-E", "-U", "-y", "-Y", "-z", "-C",
                                             "-D", "-Q", "-t", "-P"},
                                long_takes={"--output", "--upload-file", "--config", "--data", "--data-binary",
                                            "--data-raw", "--data-urlencode", "--form", "--header", "--request",
                                            "--user", "--output-dir", "--cookie", "--cookie-jar", "--cert",
                                            "--key", "--dump-header", "--trace", "--trace-ascii", "--stderr",
                                            "--json", "--url"})
        outs = [v for v in _vals(opts, "-o", "--output", "-c", "--cookie-jar", "-D", "--dump-header",
                                 "--trace", "--trace-ascii", "--stderr") if v.text not in ("-", "")]
        if _has(opts, "-O", "--remote-name", "--remote-name-all", "-J"):
            outs.append(_vals(opts, "--output-dir")[0] if _vals(opts, "--output-dir") else self._cwd_arg(st))
        self._writes(outs, st, ctx)
        for v in outs:
            if not v.dyn:
                p = self._at(v.text, st)
                if p is not None:
                    st.downloaded |= _variants(p)
        ups = _vals(opts, "-T", "--upload-file", "-K", "--config", "--cert", "--key")
        for v in _vals(opts, "-d", "--data", "--data-binary", "--data-urlencode", "-F", "--form", "--json"):
            m = re.search(r"@([^;]+)", v.text)
            if m:
                ups.append(_Arg(m.group(1), v.dyn))
        self._reads([u for u in ups if u.text != "-"], st, ctx)

    def _c_wget(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.network", "wget downloads from the network"))
        opts, ops = _split_opts(args, takes={"-O", "-P", "-o", "-a", "-i", "-e", "-U"},
                                long_takes={"--output-document", "--directory-prefix", "--post-file",
                                            "--input-file", "--body-file", "--output-file"})
        outs = [v for v in _vals(opts, "-O", "--output-document") if v.text != "-"]
        outs += _vals(opts, "-P", "--directory-prefix", "-o", "--output-file", "-a")
        if not _vals(opts, "-O", "--output-document"):
            outs.append(self._cwd_arg(st))
        self._writes(outs, st, ctx)
        for v in outs:
            if not v.dyn:
                p = self._at(v.text, st)
                if p is not None:
                    st.downloaded |= _variants(p)
        self._reads(_vals(opts, "--post-file", "-i", "--input-file", "--body-file"), st, ctx)

    def _c_nc(self, name, args, st, ctx):
        if any(a.text in ("-e", "-c", "--exec", "--sh-exec", "--lua-exec") or re.match(r"-\w*e$", a.text)
               for a in args):
            st.add(_block("shell.reverse_shell", f"{name} -e hands a shell to the network"))
            return
        st.add(_F(Tier.WIDE, "shell.network", f"{name} opens a network connection"))

    _c_ncat = _c_netcat = _c_nc

    def _c_socat(self, name, args, st, ctx):
        if any(re.match(r"(exec|system):", a.text, re.I) for a in args):
            st.add(_block("shell.reverse_shell", "socat EXEC/SYSTEM connects a program to the network"))
            return
        st.add(_F(Tier.WIDE, "shell.network", "socat relays network data"))

    def _c_rsync(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.network", "rsync copies files, possibly over the network"))
        opts, ops = _split_opts(args, takes={"-e", "-f", "-T", "-B"},
                                long_takes={"--rsh", "--exclude", "--include", "--filter", "--files-from",
                                            "--exclude-from", "--include-from", "--backup-dir", "--temp-dir",
                                            "--rsync-path", "--log-file", "--password-file"})
        if any(o.startswith("--delete") or o in ("--remove-source-files",) for o, _ in opts):
            st.add(_F(Tier.DANGEROUS, "shell.rsync.delete", "rsync with --delete removes files permanently"))
        if _vals(opts, "--password-file"):
            st.add(_block("shell.password", "it reads a password file"))
        rec = _has(opts, "-r", "-a", "--recursive", "--archive")
        local = [a for a in ops if a.dyn or not re.match(r"^([\w.-]+@)?[\w.-]+:|^rsync://", a.text)]
        if len(ops) >= 2:
            dest = ops[-1]
            srcs = [a for a in local if a is not dest]
            self._reads(srcs, st, ctx, recursive=rec)
            if dest in local:
                self._into(srcs, [dest], st, ctx, rec=rec)
        else:
            self._reads(local, st, ctx, recursive=rec)
        self._writes(_vals(opts, "--log-file", "--backup-dir", "--temp-dir"), st, ctx)
        if _has(opts, "--rsync-path") or any(v.dyn or v.text not in ("ssh", "/usr/bin/ssh")
                                             for v in _vals(opts, "-e", "--rsh")):
            st.add(_F(Tier.DANGEROUS, "shell.rsync.exec", "it tells rsync which program to run"))

    def _c_scp(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.network", "scp copies files over the network"))
        opts, ops = _split_opts(args, takes={"-i", "-F", "-P", "-o", "-c", "-l", "-S", "-J", "-D", "-X"})
        rec = _has(opts, "-r")
        local = [a for a in ops if a.dyn or not re.match(r"^([\w.-]+@)?[\w.-]+:|^scp://", a.text)]
        if len(ops) >= 2:
            dest = ops[-1]
            self._reads([a for a in local if a is not dest], st, ctx, recursive=rec)
            if dest in local:
                self._writes([dest], st, ctx)

    def _c_ssh(self, name, args, st, ctx):
        st.add(_F(Tier.WIDE, "shell.network", "ssh connects to another computer"))
        opts, _ = _split_opts(args, takes={"-i", "-F", "-o", "-p", "-l", "-L", "-R", "-D", "-J", "-W", "-b",
                                           "-c", "-E", "-e", "-I", "-m", "-O", "-Q", "-S", "-w", "-B"})
        if any(v.text.casefold().startswith(("proxycommand", "localcommand", "permitlocalcommand"))
               for v in _vals(opts, "-o")):
            st.add(_F(Tier.DANGEROUS, "shell.ssh.exec", "the ssh options run a local command"))

    def _c_gh(self, name, args, st, ctx):
        t = [a.text.casefold() for a in args if not a.text.startswith("-")]
        flags = {a.text for a in args if a.text.startswith("-")}
        if len(t) >= 2 and t[0] in ("pr", "issue", "release", "gist", "repo", "discussion") and \
                t[1] in ("create", "comment", "merge", "review", "edit", "close", "delete", "upload", "fork",
                         "rename", "archive", "reopen", "lock", "transfer", "pin"):
            st.add(_F(Tier.DANGEROUS, "shell.post", f"'gh {t[0]} {t[1]}' posts or changes something publicly"))
            return
        if t and t[0] == "api" and (flags & {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}):
            st.add(_F(Tier.DANGEROUS, "shell.post", "'gh api' with a method or fields can post or change things"))
            return
        st.add(_F(Tier.WIDE, "shell.network", "gh talks to GitHub"))

    def _c_git(self, name, args, st, ctx):
        repo = st.cwd
        i = 0
        while i < len(args):
            t = args[i].text
            if t == "-C" and i + 1 < len(args):
                nxt = args[i + 1]
                if nxt.dyn:
                    repo = None
                else:
                    repo = self._abs(nxt.text, repo) if repo is not None or nxt.text.startswith("/") else None
                i += 2
                continue
            if t == "-c" and i + 1 < len(args):
                k = args[i + 1].text.split("=", 1)[0].casefold()
                if _git_exec_key(k):
                    st.add(_F(Tier.DANGEROUS, "shell.git.config_exec", f"git -c {k} can run arbitrary commands"))
                else:
                    st.add(_F(Tier.WIDE, "shell.git.config_override", "it overrides git settings for this command"))
                i += 2
                continue
            if t.startswith(("--git-dir", "--work-tree", "--exec-path", "--namespace", "--super-prefix",
                             "--config-env")):
                st.add(_F(Tier.WIDE, "shell.git.config_override", f"it uses {t.split('=')[0]}"))
                i += 1 if "=" in t else 2
                continue
            if t.startswith("-"):
                i += 1
                continue
            break
        sub = args[i].text.casefold() if i < len(args) else ""
        rest = args[i + 1:]
        rt = [a.text for a in rest]
        rset = set(rt)
        if repo is not None:
            st.add(self._path_finding(repo, write=False))
        repo_arg = _Arg(str(repo)) if repo is not None else _Arg("\x00", dyn=True)

        def write_repo():
            self._path(st, repo_arg, write=True)

        def destructive(why):
            st.add(_F(Tier.DANGEROUS, "shell.git.destructive", why))

        for j, x in enumerate(rt):
            if x.startswith("--output=") or (x == "--output" and j + 1 < len(rt)):
                out = x.split("=", 1)[1] if "=" in x else rt[j + 1]
                self._path(st, _Arg(out, rest[j].dyn), write=True)
            elif x in ("--ext-diff", "--textconv") or x.startswith(("--open-files-in-pager", "--upload-pack",
                                                                    "--receive-pack", "--exec")) or \
                    (sub == "grep" and x.startswith("-O")):
                st.add(_F(Tier.DANGEROUS, "shell.git.config_exec", f"git {sub} {x.split('=')[0]} can run programs"))

        if sub in ("", "status", "log", "diff", "show", "rev-parse", "ls-files", "ls-tree", "blame", "describe",
                   "shortlog", "grep", "cat-file", "show-ref", "whatchanged", "help", "version", "--version",
                   "count-objects", "for-each-ref", "name-rev", "merge-base", "cherry", "rev-list", "check-ignore",
                   "check-attr", "var", "annotate", "range-diff", "verify-commit", "verify-tag", "fsck", "diff-tree",
                   "diff-files", "diff-index", "show-branch", "ls-remote-local"):
            return
        if sub in ("push",):
            if rset & {"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete", "-d",
                       "--prune"} or any(x.startswith(("+", ":", "--force-with-lease=")) for x in rt):
                destructive("a force push or remote delete can destroy history on the server")
            else:
                st.add(_F(Tier.WIDE, "shell.git.network", "git push sends commits to a server"))
            return
        if sub in ("pull", "fetch", "clone", "ls-remote", "request-pull", "svn", "p4", "archive" if "--remote" in
                   " ".join(rt) else "_"):
            st.add(_F(Tier.WIDE, "shell.git.network", f"git {sub} talks to a server"))
            if sub == "clone":
                ops = [a for a in rest if not a.text.startswith("-")]
                self._writes(ops[1:2] or [self._cwd_arg(st)], st, ctx)
            elif sub == "pull":
                write_repo()
            return
        if sub == "send-email":
            st.add(_F(Tier.DANGEROUS, "shell.send", "git send-email sends mail"))
            return
        if sub == "branch":
            if rset & {"-D", "--delete --force"} or ({"-d", "--delete"} & rset and {"-f", "--force"} & rset):
                destructive("git branch -D deletes a branch even if it isn't merged")
            elif not [x for x in rt if not x.startswith("-")] or rset & {"-a", "-r", "-v", "-vv", "--list", "-l",
                                                                         "--show-current", "--contains", "--merged"}:
                return
            else:
                write_repo()
            return
        if sub == "tag":
            if not rt or rset & {"-l", "--list", "-n", "--contains", "--points-at"}:
                return
            write_repo()
            return
        if sub == "remote":
            if not rt or rt == ["-v"] or rset & {"get-url"}:
                return
            if rt[0] in ("show", "update", "prune"):
                st.add(_F(Tier.WIDE, "shell.git.network", f"git remote {rt[0]} talks to a server"))
                return
            write_repo()
            return
        if sub == "config":
            if rset & {"--get", "--list", "-l", "--get-all", "--get-regexp", "--show-origin", "--get-urlmatch"} or \
                    (len([x for x in rt if not x.startswith("-")]) == 1 and not rset & {"--unset", "--unset-all"}) \
                    or (rt and rt[0] in ("get", "list")):
                return
            keys = [x for x in rt if not x.startswith("-")]
            key = keys[1 if keys and keys[0] in ("set", "unset") else 0].casefold() if keys else ""
            if _git_exec_key(key):
                st.add(_F(Tier.DANGEROUS, "shell.git.config_exec", f"setting {key} lets git run arbitrary commands"))
            elif rset & {"--global", "--system"}:
                st.add(_F(Tier.WIDE, "shell.git.config_global", "it changes your global git settings"))
            else:
                write_repo()
            return
        if sub == "reset":
            if rset & {"--hard", "--merge", "--keep"}:
                destructive("git reset --hard throws away uncommitted changes")
            else:
                write_repo()
            return
        if sub == "clean":
            if rset & {"-n", "--dry-run"}:
                return
            destructive("git clean deletes untracked files permanently")
            return
        if sub in ("checkout", "switch"):
            if "--" in rset or "." in rset or rset & {"-f", "--force", "--discard-changes", "-p", "--patch"}:
                destructive(f"git {sub} with these options throws away uncommitted changes")
            else:
                write_repo()
            return
        if sub == "restore":
            if rset & {"--staged", "-S"} and not rset & {"--worktree", "-W"}:
                write_repo()
            else:
                destructive("git restore throws away uncommitted changes")
            return
        if sub == "stash":
            if rt and rt[0] in ("drop", "clear"):
                destructive(f"git stash {rt[0]} deletes stashed work")
            elif rt and rt[0] in ("list", "show"):
                return
            else:
                write_repo()
            return
        if sub in ("reflog",):
            if rt and rt[0] in ("expire", "delete"):
                destructive("it deletes reflog entries, the safety net for lost commits")
            return
        if sub in ("gc", "prune"):
            if sub == "prune" or any(x.startswith("--prune") for x in rt):
                destructive("it permanently deletes unreachable commits")
            else:
                write_repo()
            return
        if sub in ("filter-branch", "filter-repo", "replace"):
            destructive(f"git {sub} rewrites history")
            return
        if sub == "update-ref" and "-d" in rset:
            destructive("git update-ref -d deletes a ref")
            return
        if sub == "worktree":
            if rt and rt[0] == "list":
                return
            if rt and rt[0] == "remove" and rset & {"-f", "--force"}:
                destructive("it force-removes a worktree with its changes")
                return
            write_repo()
            return
        if sub == "submodule":
            if rt and rt[0] == "foreach":
                cmdtext = " ".join(x.text for x in rest[1:] if not x.text.startswith("--"))
                self._run(cmdtext, st.child())
            st.add(_F(Tier.WIDE, "shell.git.network", "git submodule may fetch from servers"))
            write_repo()
            return
        if sub == "bisect" and rt and rt[0] == "run":
            self._dispatch(list(rest[1:]), st, ctx)
            write_repo()
            return
        if sub in ("rebase",):
            for k, x in enumerate(rt):
                if x in ("-x", "--exec") and k + 1 < len(rt):
                    self._run(rt[k + 1], st.child())
                elif x.startswith("--exec="):
                    self._run(x.split("=", 1)[1], st.child())
            write_repo()
            return
        if sub in ("add", "commit", "merge", "cherry-pick", "revert", "init", "mv", "rm", "apply", "am", "notes",
                   "mergetool", "difftool", "format-patch", "bundle", "sparse-checkout", "lfs", "maintenance",
                   "update-index", "commit-tree", "write-tree", "read-tree", "hash-object", "pack-refs",
                   "repack", "symbolic-ref", "update-ref", "checkout-index", "archive"):
            if sub in ("mergetool", "difftool") and any(x.startswith(("--extcmd", "-x", "--tool-cmd")) for x in rt):
                st.add(_F(Tier.WIDE, "shell.git.config_override", f"git {sub} runs an external command"))
            if sub == "init" and [a for a in rest if not a.text.startswith("-")]:
                self._writes([a for a in rest if not a.text.startswith("-")][:1], st, ctx)
                return
            if sub == "archive":
                outs = [rest[k + 1] for k, x in enumerate(rt) if x in ("-o", "--output") and k + 1 < len(rest)]
                outs += [_Arg(x.split("=", 1)[1]) for x in rt if x.startswith("--output=")]
                self._writes(outs, st, ctx)
                return
            write_repo()
            return
        st.add(_F(Tier.WIDE, "shell.git.unknown", f"Timmy doesn't know 'git {sub}' (it may be an alias)"))

    def _pkg(self, name, args, st, ctx):
        verbs = [a.text.casefold() for a in args if not a.text.startswith("-")]
        v = verbs[0] if verbs else ""
        if name in ("npx", "pnpx", "uvx") or v in _INSTALL_VERBS or \
                (v in ("pip", "tool", "cask", "self") and len(verbs) > 1 and verbs[1] in _INSTALL_VERBS):
            st.add(_F(Tier.WIDE, "shell.install", f"{name} {v} installs or runs downloaded software"))
            return
        if name == "brew" and v == "services":
            st.add(_F(Tier.WIDE, "shell.install", "brew services starts background services"))
            return
        st.add(_F(Tier.WIDE, "shell.package_manager", f"{name} manages software and may use the network"))

    # --- shells & interpreters

    def _script_file(self, name: str, a: _Arg, st: _St) -> None:
        if a.dyn:
            self._dynamic_cmd(a, st, f"runs a {name} script")
            return
        p = self._at(a.text, st)
        if p is not None and _variants(p) & st.downloaded:
            st.add(_block("shell.download_exec", f"it runs {a.text}, which this same command downloaded"))
            return
        st.add(_F(Tier.WIDE, "shell.script", f"it runs the script {a.text}"))
        if p is not None:
            st.add(self._path_finding(p, write=False))
            self._read_script(a.text, p, name, st)

    def _read_script(self, shown: str, p: Path, name: str | None, st: _St) -> None:
        """What is in the script counts as much as the line that starts it (D-69). Before this, "sudo ls" was blocked, but the
        same words written to a file first and then run were not. ``name``: what runs it; None = the file's own first line says."""
        unseen = _F(Tier.WIDE, "shell.script.unseen", f"it runs {shown}, and Timmy can't see what will be in it", always_ask=True)
        if _variants(p) & st.written:
            st.add(unseen)                 # this same command changes it first
            return
        if f"script {p}" in st.seen or self._path_finding(p, write=False).blocked:
            return                         # read already (scripts can call each other in circles)
        st.seen.add(f"script {p}")
        try:
            if not p.is_file():
                raise OSError("not a file")
            if p.stat().st_size > _MAX_SCRIPT:
                with p.open("rb") as f:
                    if name is not None or b"\0" not in f.read(4096):
                        st.add(unseen)
                return
            raw = p.read_bytes()
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            if name is not None or b"\0" not in raw:
                st.add(unseen)
            return                         # a compiled program: nothing to read, "shell.script" says so
        except OSError:
            st.add(unseen)
            return
        if name is None:
            if "\0" in text:
                return
            m = re.match(r"#!\s*(?:\S*/env\s+(?:-\S+\s+)*)?(\S+)", text)
            name = _cmd_name(m.group(1)) if m else "sh"
        inside = st.child()
        inside.findings = []
        if name in _SHELLS or name in ("source", "."):
            self._run(text, inside)
        elif name == "osascript":
            self._osa(text, "applescript", inside)
        else:
            self._inline(text, name, inside)
        for f in inside.findings:
            if f.blocked and f.rule.startswith("shell.inline_code"):       # a guess about a whole program: ask, don't refuse
                f = _F(Tier.DANGEROUS, f.rule, f.reason)
            if f.blocked or f.tier >= Tier.DANGEROUS or f.always_ask:
                st.add(dataclasses.replace(f, reason=f"inside {shown}, {f.reason}"))

    def _stdin_code(self, name: str, kind: str, st: _St, ctx: _Ctx) -> None:
        """An interpreter reading its program from stdin."""
        if ctx.stdin_text is not None:
            if ctx.stdin_dyn:
                self._dynamic_cmd(_Arg("\x00", dyn=True), st, f"feeds {name} a script")
            self._code(kind, ctx.stdin_text.replace("\x00", ""), st)
            return
        if ctx.stdin_file is not None:
            self._script_file(name, ctx.stdin_file, st)
            return
        if ctx.upstream or st.stdin_unknown:
            up_names = set()
            for c in ctx.upstream:
                if c.words:
                    up_names.add(_cmd_name(_plain(c.words[0]) or "?"))
            lit = self._literal_cmds(ctx.upstream, st) if ctx.upstream else None
            if lit is not None and not up_names & _DECODERS - {"printf"}:
                self._code(kind, lit, st)
                return
            if up_names & _NETWORK:
                st.add(_block("shell.pipe_to_shell", f"it pipes a download straight into {name}"))
            else:
                st.add(_block("shell.pipe_to_shell", f"it pipes text Timmy can't check straight into {name}"))
            return
        st.add(_F(Tier.WIDE, "shell.interactive", f"it starts an interactive {name}"))

    def _code(self, kind: str, code: str, st: _St) -> None:
        if kind == "shell":
            self._run(code, st.child())
        elif kind.startswith("osa:"):
            self._osa(code, kind[4:], st)
        else:
            self._inline(code, kind, st)

    def _shell(self, name, args, st, ctx):
        i = 0
        code_next = False
        while i < len(args):
            a = args[i]
            t = a.text
            if a.dyn or not t.startswith(("-", "+")) or t in ("-", "--"):
                break
            if t in ("-o", "+o", "--rcfile", "--init-file", "-O", "+O"):
                i += 2
                continue
            if not t.startswith("--") and "c" in t[1:]:
                code_next = True
            i += 1
        if i < len(args) and args[i].text == "--":
            i += 1
        if code_next:
            if i >= len(args):
                return
            a = args[i]
            if a.dyn:
                self._dynamic_cmd(a, st, f"runs {name} -c with a command")
                pre = a.text.split("\x00", 1)[0]
                if pre.strip():
                    self._run(pre, st.child())
                return
            self._run(a.text, st.child())
            return
        if i < len(args) and args[i].text != "-" and not any(args[j].text == "-s" for j in range(i)):
            self._script_file(name, args[i], st)
            return
        self._stdin_code(name, "shell", st, ctx)

    def _interp(self, name, args, st, ctx):
        codeflags = _INTERP_CODE.get(name, set())
        valopts = _INTERP_VALUE_OPTS.get(name, set())
        i = 0
        codes: list[_Arg] = []
        module = None
        while i < len(args):
            a = args[i]
            t = a.text
            if a.dyn or not t.startswith("-") or t == "-":
                break
            if t == "--":
                i += 1
                break
            if t in codeflags or t.casefold() in codeflags:
                if i + 1 < len(args):
                    codes.append(args[i + 1])
                i += 2
                continue
            m = re.match(r"-[A-Za-z]*?([ceErp])(.+)$", t)
            if m and "-" + m.group(1) in codeflags and not t.startswith("--"):
                codes.append(_Arg(m.group(2), a.dyn, a.glob, a.taint, a.quoted))
                i += 1
                continue
            if t.startswith("-") and not t.startswith("--") and t[-1:] in "ceErp" and "-" + t[-1] in codeflags:
                if i + 1 < len(args):
                    codes.append(args[i + 1])
                i += 2
                continue
            if t == "-m" and name in ("python", "pypy"):
                module = args[i + 1].text if i + 1 < len(args) else ""
                i += 2
                break
            if t in valopts:
                i += 2
                continue
            i += 1
        if name == "deno" and i < len(args) and args[i].text == "eval" and i + 1 < len(args):
            codes.append(args[i + 1])
        if codes:
            for c in codes:
                if c.dyn:
                    self._dynamic_cmd(c, st, f"runs {name} code")
                self._inline(c.text.replace("\x00", ""), name, st)
            return
        if module is not None:
            if module == "pip":
                self._pkg("pip", args[i:], st, ctx)
            elif module in ("json.tool", "tabnanny", "py_compile", "this", "calendar", "platform", "sysconfig",
                            "site", "pydoc"):
                self._reads([a for a in args[i:] if not a.text.startswith("-")], st, ctx)
            elif module in ("http.server", "smtpd", "ftplib", "smtplib", "urllib.request", "webbrowser"):
                st.add(_F(Tier.WIDE, "shell.network", f"python -m {module} uses the network"))
            else:
                st.add(_F(Tier.WIDE, "shell.script", f"it runs the python module {module}"))
            return
        if i < len(args) and args[i].text != "-":
            if name == "deno" and args[i].text in ("run", "task", "test", "serve", "install", "compile"):
                st.add(_F(Tier.WIDE, "shell.script", f"deno {args[i].text} runs code"))
                return
            self._script_file(name, args[i], st)
            return
        self._stdin_code(name, name, st, ctx)

    def _looks_like_command(self, text: str) -> bool:
        w = text.strip().split()
        if not w:
            return False
        n = _cmd_name(w[0])
        return bool(n in _PRIV or n in _DISK_BLOCK or n in _SHELLS or n in _NETWORK or n in _READ_ONLY
                    or n in _PKG or n in ("rm", "unlink", "shred", "srm", "mv", "cp", "chmod", "chown", "kill",
                                          "killall", "defaults", "launchctl", "osascript", "security", "diskutil",
                                          "csrutil", "spctl", "pmset", "networksetup", "systemsetup", "tccutil",
                                          "open", "touch", "mkdir", "tee", "find", "xargs", "eval", "ln")
                    or self._handler(n) is not None)

    def _inline(self, code: str, lang: str, st: _St) -> None:
        """Inline interpreter code (python -c, perl -e, node -e …): never parsed fully, so ≥ Tier 2."""
        self._scan_protected(_Arg(code), st)
        net = re.search(r"urllib|requests\.|http\.client|urlopen|socket\.|\bfetch\s*\(|https?://|net::http|open-uri|"
                        r"lwp::|\bcurl\b|\bwget\b|httpx|aiohttp|http\.get|https\.get|io::socket", code, re.I)
        execs = re.search(r"\bexec\s*\(|\beval\s*\(|os\.system|subprocess|popen|child_process|execsync|spawn\s*\(|"
                          r"\bsystem\s*\(|`|\bFunction\s*\(|\bcompile\s*\(|__import__|importlib|os\.exec|"
                          r"runtime\.getruntime|\bqx\b|%x\(|\bexec\b", code, re.I)
        decode = re.search(r"b64decode|base64|fromcharcode|codecs\.decode|rot.?13|zlib\.decompress|marshal\.loads|"
                           r"pickle\.loads|bytes\.fromhex|unhexlify|\\x[0-9a-f]{2}.*\\x[0-9a-f]{2}|atob\s*\(|"
                           r"buffer\.from\([^)]*base64", code, re.I)
        if net and execs:
            st.add(_block("shell.inline_code.download_exec", "the inline code downloads code and runs it"))
            return
        if decode and execs:
            st.add(_block("shell.inline_code.obfuscated", "the inline code decodes hidden text and runs it"))
            return
        if re.search(r"rmtree|os\.remove|os\.unlink|\.unlink\s*\(|os\.rmdir|\.rmdir\s*\(|removedirs|"
                     r"fs\.(rm|rmdir|unlink|rmSync|unlinkSync|rmdirSync)|rimraf|FileUtils\.rm|File\.delete|"
                     r"\bunlink\b|\brm\s+-|\btruncate\s*\(", code, re.I):
            st.add(_F(Tier.DANGEROUS, "shell.inline_code.delete", "the inline code deletes files permanently"))
        if execs:
            for lit in re.findall(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"", code):
                s = lit[0] or lit[1]
                if self._looks_like_command(s):
                    self._run(s, st.child())
        if net:
            st.add(_F(Tier.WIDE, "shell.inline_code.network", "the inline code uses the network"))
        st.add(_F(Tier.WIDE, "shell.inline_code", f"it runs inline {lang} code, which Timmy can't fully check"))

    # ------------------------------------------------------------ AppleScript / JXA

    def _osa(self, script: str, lang: str, st: _St) -> None:
        self._scan_protected(_Arg(script), st)
        low = script.casefold()
        if re.search(r"with\s+administrator\s+privileges|withadministratorprivileges|administratorprivileges", low):
            st.add(_block("osa.admin", "the script asks for administrator rights"))
        if re.search(r"\bkeychain\b", low):
            st.add(_block("osa.keychain", "the script reaches into the Keychain"))
        js = lang.startswith(("javascript", "js", "jxa"))
        if js:
            st.add(_F(Tier.WIDE, "osa.jxa", "JavaScript for Automation can reach any part of macOS, and Timmy can't "
                                            "check it as closely as AppleScript"))
            if _JXA_DYNAMIC.search(_js_blank(script)):
                st.add(_F(Tier.DANGEROUS, "osa.dynamic_script", "the script builds names or code at run time, or calls "
                                                                "macOS directly"))
        # shell commands embedded in the script
        for sh in (_jxa_shell_calls(script) if js else _osa_shell_calls(script)):
            if sh is None:
                st.add(_F(Tier.DANGEROUS, "osa.dynamic_shell", "the script runs a shell command built at run time"))
                continue
            text, has_pw = sh
            if has_pw:
                st.add(_block("osa.password", "the script passes a password to a shell command"))
            self._run(text, st.child())
        bare = _strip_osa_strings(script, js).casefold()
        for m in re.finditer(r"\brun\s+script\s+(\"(?:[^\"\\]|\\.)*\")?", script, re.I):
            if m.group(1):
                self._osa(_osa_unquote(m.group(1)), lang, st.child())
            else:
                st.add(_F(Tier.DANGEROUS, "osa.dynamic_script", "the script runs another script built at run time"))
        if re.search(r"\b(load|store)\s+script\b", bare):
            st.add(_F(Tier.DANGEROUS, "osa.dynamic_script", "the script loads code from a file"))
        if re.search(r"\bdo\s+javascript\b|\bexecute\b[^\n]*\bjavascript\b|\.dojavascript\s*\(", bare):
            st.add(_F(Tier.DANGEROUS, "osa.browser_js", "the script runs JavaScript in your own browser, where you're "
                                                        "signed in"))
        for m in re.finditer(r"\bopen\s+location\b\s*(\"(?:[^\"\\]|\\.)*\")?", script, re.I):
            st.add(self._url_finding(_osa_unquote(m.group(1))) if m.group(1) else
                   _F(Tier.WIDE, "open_url.scheme", "it opens a link built at run time"))
        if re.search(r"\bsend\b", bare):
            st.add(_F(Tier.DANGEROUS, "osa.send", "the script sends a message or mail"))
        apps = _osa_apps(script)
        procs = {_app_key(m.group(1)) for m in re.finditer(r'\bprocess\s+(?:id\s+)?"([^"]+)"', script, re.I)}
        typing = re.search(r"\bkeystroke\b|\bkey\s+code\b|\.key(stroke|code)\s*\(", bare)
        if (apps | procs) & _TERMINALS and (typing or re.search(r"\bdo\s+script\b|\bwrite\b|\.doscript\s*\(", bare)):
            st.add(_F(Tier.DANGEROUS, "osa.terminal", "the script types a command into a terminal window"))
        if (apps | procs) & _MSG_APPS and typing:
            st.add(_F(Tier.DANGEROUS, "osa.send", "the script presses keys in a mail or chat app, which can send"))
        if (apps | procs) & _SELF_APPS and (typing or re.search(r"\bclick\b|\bperform\b|\bset\b", bare)):
            st.add(_block("ui.self", "the script would operate Timmy's own window"))
        if procs & _SETTINGS_APPS and (typing or re.search(r"\bclick\b|\bperform\b|\bset\s+value\b", bare)):
            st.add(_F(Tier.DANGEROUS, "osa.system_settings", "the script changes System Settings"))
        if re.search(r"\bclick\b|\bperform\s+action\b", bare):
            hit = next((h for x in _osa_strings(script) if (h := outward_label(x) or
                                                            (_EMPTY_TRASH.search(x) and "empty the Trash"))), None)
            if hit:
                st.add(_F(Tier.DANGEROUS, "ui.outward", f"the script clicks {hit!r}: it may buy, send, post or delete"))
        msg_apps = sorted(apps & _MSG_APPS)
        share_apps = sorted(apps & _SHARE_APPS)
        if msg_apps and _MSG_VERBS.search(bare):
            st.add(_F(Tier.DANGEROUS, "osa.send",
                      f"the script writes or sends a message in {msg_apps[0].title()} (recipients, send, reply…)"))
        elif share_apps and _SHARE_VERBS.search(bare):
            st.add(_F(Tier.DANGEROUS, "osa.send",
                      f"the script shares or sends invitations from {share_apps[0].title()}"))
        if re.search(r"\bempty\b(\s+the)?\s+trash|emptytrash|\.empty\s*\(", bare):
            st.add(_F(Tier.DANGEROUS, "osa.empty_trash", "the script empties the Trash (permanent delete)"))
        if re.search(r"\b(shut\s*down|restart|log\s*out)\b|\.shutdown\s*\(|\.restart\s*\(|\.logout\s*\(", bare):
            st.add(_F(Tier.DANGEROUS, "osa.power", "the script shuts down, restarts or logs out"))
        settings_app = re.search(r'application\s+(id\s+)?"(system settings|system preferences|'
                                 r'com\.apple\.systempreferences|com\.apple\.systemsettings)"|'
                                 r"application\(['\"](system settings|system preferences)['\"]\)", low)
        bare_set = _mask_local_sets(bare)   # "set end of out to …" on the script's own list isn't an app change
        modifies = re.search(r"\b(make|delete|move|duplicate|save|close|quit|click|keystroke|key\s+code|eject|"
                             r"mount|import|export|print|reload|create|remove|rename|update|sync|write|perform|"
                             r"set\s+(the\s+)?clipboard|set\s+volume|do\s+javascript|select)\b|"
                             r"\bset\s+[^\n]*?\bof\b[^\n]*?\bto\b|\bset\s+(the\s+)?(value|selected|enabled|"
                             r"contents|name|position|size|bounds)\b", bare_set)
        if js:
            modifies = modifies or re.search(r"\.(make|delete|move|duplicate|save|close|quit|click|keystroke|keyCode|"
                                             r"setTheClipboardTo|doJavaScript|openLocation)\s*\(|"
                                             r"\.\w+\s*=[^=]|\$\.|objc\.import|\.set\w*\s*\(", bare, re.I)
        if settings_app and modifies:
            st.add(_F(Tier.DANGEROUS, "osa.system_settings", "the script changes System Settings"))
        if re.search(r"security\s+preferences|login\s+item|\bmake\s+new\s+login\s+item", bare):
            st.add(_F(Tier.DANGEROUS, "osa.persistence", "the script changes login items or security preferences"))
        if re.search(r"\bkeystroke\b|\.keystroke\s*\(", bare):
            if re.search(r"password|passcode|\bpin\b", low):
                st.add(_F(Tier.DANGEROUS, "osa.password", "the script types into what looks like a password field"))
            for s in _osa_strings(script):
                if find_card_numbers(s):
                    st.add(_block("osa.secret", "the script types what looks like a card number"))
            st.add(_F(Tier.WIDE, "osa.keystroke", "the script types keystrokes into an app"))
        if modifies:
            st.add(_F(Tier.WIDE, "osa.modify", "the script changes app state or data"))
        else:
            st.add(_F(Tier.CONTAINED, "osa.read_only", "the script only reads app state or opens an app"))


# ---------------------------------------------------------------- helpers

def _count_consumed(args: list[_Arg], takes: set[str], long_takes: Iterable[str] = ()) -> int:
    """How many leading args are options (with their values) before the command."""
    long_takes = set(long_takes)
    i = 0
    while i < len(args):
        a = args[i]
        t = a.text
        if a.dyn or not t.startswith("-") or t == "-":
            break
        if t == "--":
            return i + 1
        if t.startswith("--"):
            i += 2 if (t in long_takes and "=" not in t) else 1
            continue
        if t in takes:
            i += 2
            continue
        if t[:2] in takes and len(t) > 2:
            i += 1
            continue
        consumed = False
        for j in range(1, len(t)):
            if "-" + t[j] in takes:
                i += 1 if j < len(t) - 1 else 2
                consumed = True
                break
        if not consumed:
            i += 1
    return i


def _git_exec_key(k: str) -> bool:
    return bool(re.match(r"(core\.(sshcommand|pager|editor|fsmonitor|hookspath|askpass|gitproxy|alternaterefscommand)|"
                         r"alias\..*|credential\..*|.*\.(command|cmd|helper|textconv|clean|smudge|process|tool)$|"
                         r"sequence\.editor|uploadpack\..*|receive\..*|protocol\..*\.allow|include\.path|"
                         r"includeif\..*|diff\.external|gpg\.program|gpg\..*\.program)", k))


def _printf(fmt: str, args: list[str]) -> str | None:
    out, ai, i = [], 0, 0
    f = _decode_escapes(fmt)[1]
    while i < len(f):
        c = f[i]
        if c == "%" and i + 1 < len(f):
            d = f[i + 1]
            if d == "%":
                out.append("%")
            elif d in "sb":
                a = args[ai] if ai < len(args) else ""
                out.append(_decode_escapes(a)[1] if d == "b" else a)
                ai += 1
            elif d in "dic":
                out.append(args[ai] if ai < len(args) else "")
                ai += 1
            else:
                return None
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _walk_strings(v: Any) -> Iterable[str]:
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _walk_strings(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _walk_strings(x)


_OSA_STR = re.compile(r'"(?:[^"\\]|\\.)*"')


_PLAIN_RHS = re.compile(r"""^\s*(\{|"|'|\(?\s*current\s+date|-?\d|true\b|false\b|missing\s+value|""|\[)""", re.I)


def _mask_local_sets(script: str) -> str:
    """Hide `set <prop> of <v> to` when <v> is the script's OWN plain variable (first assigned a literal list,
    string, number, boolean or `current date`, or derived from such a variable by arithmetic). Anything that
    first held an app object (`set m to message 1 of inbox`) stays visible, so changing it still counts as a
    modification. Conservative on purpose: unknown → not masked."""
    plain: set[str] = set()
    for m in re.finditer(r"(?im)^\s*set\s+([a-z_]\w*)\s+to\s+(.+)$", script):
        name, rhs = m.group(1).lower(), m.group(2)
        if name in ("the", "end", "beginning"):
            continue
        first = re.match(r"\s*\(?\s*([a-z_]\w*)", rhs, re.I)
        if _PLAIN_RHS.match(rhs) or (first and first.group(1).lower() in plain and
                                     re.fullmatch(r"[\w\s()+\-*/.]+", rhs.strip())):
            plain.add(name)
        else:
            plain.discard(name)   # reassigned to something we can't vouch for
    if not plain:
        return script
    alt = "|".join(sorted(map(re.escape, plain), key=len, reverse=True))
    return re.sub(r"(?i)\bset\s+(?:end|beginning|item\s+-?\d+|\w+)\s+of\s+(?:" + alt + r")\s+to\b",
                  "localassign", script)


def _osa_unquote(s: str) -> str:
    inner = s[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), inner)


def _osa_strings(script: str) -> list[str]:
    return [_osa_unquote(m.group(0)) for m in _OSA_STR.finditer(script)] + \
        [m.group(1) for m in re.finditer(r"'((?:[^'\\]|\\.)*)'", script)]


def _strip_osa_strings(script: str, js: bool) -> str:
    s = _OSA_STR.sub('""', script)
    if js:
        s = re.sub(r"'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`", "''", s)
        return re.sub(r"(?m)//[^\n]*$", " ", s)
    s = re.sub(r"\(\*.*?\*\)", " ", s, flags=re.S)
    return re.sub(r"(?m)(--|#)[^\n]*$", " ", s)


def _osa_shell_calls(script: str) -> list[tuple[str, bool] | None]:
    """Find `do shell script <expr>`.

    Returns, per call, (shell text, passes_password) where non-literal pieces of
    the expression become "$__OSA" (unknown at check time), or None when even the
    command name is built at run time.
    """
    out: list[tuple[str, bool] | None] = []
    for m in re.finditer(r"do\s+shell\s+script\b", script, re.I):
        rest = script[m.end():]
        nl = rest.find("\n")
        expr = rest if nl < 0 else rest[:nl]
        masked = _OSA_STR.sub(lambda x: '"' + "x" * (len(x.group(0)) - 2) + '"', expr)
        kw = re.search(r"\b(with\s+administrator|without\s+altering|altering\s+line|user\s+name|password)\b",
                       masked, re.I)
        has_pw = bool(kw and kw.group(1).casefold().startswith(("user", "password")))
        if kw:
            expr, masked = expr[:kw.start()], masked[:kw.start()]
        # split on top-level & (outside strings), using the masked copy for positions
        cuts = [i for i, c in enumerate(masked) if c == "&"]
        pieces, last = [], 0
        for c in cuts:
            pieces.append(expr[last:c])
            last = c + 1
        pieces.append(expr[last:])
        texts, dyn_first = [], False
        for idx, piece in enumerate(pieces):
            p = re.sub(r"(?i)^\s*\(?\s*(the\s+)?quoted\s+form\s+of\s+", "", piece).strip().rstrip(")").strip()
            mm = _OSA_STR.fullmatch(p)
            if mm:
                texts.append(_osa_unquote(mm.group(0)))
            elif p:
                if idx == 0:
                    dyn_first = True
                texts.append(' "$__OSA" ')
        if dyn_first or not texts:
            out.append(None)
        else:
            out.append(("".join(texts), has_pw))
    return out


def _jxa_shell_calls(script: str) -> list[tuple[str, bool] | None]:
    out: list[tuple[str, bool] | None] = []
    for m in re.finditer(r"doShellScript\s*\(", script):
        try:
            end, inner = _scan_parens(script, m.end())
        except _ParseError:
            out.append(None)
            continue
        args = inner.split(",", 1)
        expr = args[0].strip()
        has_pw = bool(len(args) > 1 and re.search(r"password|administratorPrivileges", args[1], re.I))
        pieces = re.split(r"\s*\+\s*", expr)
        texts = []
        dyn_first = False
        for idx, p in enumerate(pieces):
            mm = re.fullmatch(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|`((?:[^`\\$]|\\.)*)`", p.strip())
            if mm:
                texts.append(_decode_escapes(next(g for g in mm.groups() if g is not None))[1])
            else:
                if idx == 0:
                    dyn_first = True
                texts.append(' "$__OSA" ')
        out.append(None if dyn_first else ("".join(texts), has_pw))
    return out


# ---------------------------------------------------------------- module-level API

@lru_cache(maxsize=1)
def _default_policy() -> Policy:
    import yaml

    from ..config import CONFIG_DIR, Config
    data = yaml.safe_load((CONFIG_DIR / "timmy.example.yaml").read_text())
    return Policy(Config(data, {}))


def classify_shell(cmd: str, cwd: Path, *, policy: Policy | None = None) -> tuple[Tier, str, str, bool]:
    """Classify a shell command string without running it.

    Returns (tier, rule, reason, blocked). Uses the repo's default safety config
    unless a Policy is passed (Policy.classify_shell is the same thing).
    """
    return (policy or _default_policy()).classify_shell(cmd, cwd)


__all__ = ["Tier", "Action", "Decision", "Proposal", "Policy", "classify_shell", "outward_label"]
