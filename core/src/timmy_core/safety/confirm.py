"""Asking the user before Tier 2/3 actions.

``TerminalBroker`` prints the request to stderr and reads the answer from
``/dev/tty`` (never stdin, so piped input can't answer for the user). No answer
before the timeout means **no**. Tier 3 (``require_click``) needs the full word
``yes``; a bare ``y`` is refused.

``ScriptedBroker`` answers from a table, for tests and evals.

Takeover (Phase 3): when a page needs the user (a login, a CAPTCHA, a bot wall),
the agent loop shows the browser window and calls ``TakeoverBroker.handoff``.
``TerminalTakeoverBroker`` waits for Enter on ``/dev/tty`` ('stop' cancels; no
answer before the timeout, default 600 s, also cancels). ``ScriptedTakeoverBroker``
hands back (or not) on its own, for tests and evals.
"""
from __future__ import annotations

import asyncio
import os
import select
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, TextIO, runtime_checkable

from .policy import Decision

InputFn = Callable[[str, float], "str | None"]   # (prompt, timeout_s) -> answer, or None on timeout


@dataclass
class ConfirmRequest:
    tool: str
    args: dict
    decision: Decision
    plain: str                       # one sentence: what it wants to do
    source: str | None = None        # untrusted source that came right before, if any


@runtime_checkable
class ConfirmBroker(Protocol):
    async def ask(self, req: ConfirmRequest, timeout_s: float) -> bool: ...


def _tty_input(prompt: str, timeout_s: float, tty_path: str = "/dev/tty") -> str | None:
    """Read one line from the controlling terminal, or None on timeout / no terminal."""
    try:
        fd = os.open(tty_path, os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return None
    try:
        try:
            import termios
            termios.tcflush(fd, termios.TCIFLUSH)      # drop type-ahead so nothing answers early
        except Exception:
            pass
        os.write(fd, prompt.encode())
        r, _, _ = select.select([fd], [], [], max(0.0, timeout_s))
        if not r:
            os.write(fd, b"\n")
            return None
        data = b""
        while not data.endswith(b"\n") and len(data) < 1024:
            chunk = os.read(fd, 256)
            if not chunk:
                break
            data += chunk
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r and data:
                break
        return data.decode("utf-8", "replace").strip()
    finally:
        os.close(fd)


def _summarise_args(args: dict, limit: int = 300) -> str:
    try:
        from .audit import redact
    except Exception:  # pragma: no cover
        def redact(s: str) -> str:
            return s
    parts = []
    for k, v in (args or {}).items():
        s = v if isinstance(v, str) else repr(v)
        s = redact(" ".join(str(s).split()))
        parts.append(f"{k}={s[:160] + '…' if len(s) > 160 else s}")
    out = "  ".join(parts)
    return out if len(out) <= limit else out[:limit] + "…"


class TerminalBroker:
    def __init__(self, cfg: Any = None, *, timeout_s: float | None = None,
                 input_fn: InputFn | None = None, out: TextIO | None = None):
        if timeout_s is None:
            try:
                timeout_s = float(cfg.data["safety"].get("confirm_timeout_sec", 20))
            except Exception:
                timeout_s = 20.0
        self.timeout_s = float(timeout_s)
        self.input_fn: InputFn = input_fn or _tty_input
        self.out = out

    def render(self, req: ConfirmRequest) -> str:
        d = req.decision
        tier = int(getattr(d, "tier", 2))
        lines = [
            "",
            f"── Timmy wants to act (tier {tier}{', needs a deliberate yes' if d.require_click else ''}) ──",
            f"  {req.plain}",
            f"  tool: {req.tool}   {_summarise_args(req.args)}",
            f"  why it asks: {d.reason}  [{d.rule}]",
        ]
        if getattr(d, "always_ask", False):
            lines.append("  (Timmy asks about this every time, even in trust mode)")
        if req.source:
            lines.append(f"  ⚠ this comes right after untrusted content from {req.source}")
        return "\n".join(lines) + "\n"

    def _prompt(self, req: ConfirmRequest, timeout_s: float) -> str:
        if req.decision.require_click:
            return f"Type 'yes' to allow, anything else denies ({int(timeout_s)} s): "
        return f"Allow? [y/N] ({int(timeout_s)} s): "

    @staticmethod
    def accepts(answer: str | None, require_click: bool) -> bool:
        if answer is None:
            return False
        a = answer.strip().casefold()
        if require_click:
            return a == "yes"
        return a in ("y", "yes")

    async def ask(self, req: ConfirmRequest, timeout_s: float | None = None) -> bool:
        t = self.timeout_s if timeout_s is None else float(timeout_s)
        out = self.out or sys.stderr
        try:
            out.write(self.render(req))
            out.flush()
        except Exception:
            pass
        try:
            answer = await asyncio.wait_for(asyncio.to_thread(self.input_fn, self._prompt(req, t), t), t + 1.0)
        except (asyncio.TimeoutError, Exception):
            answer = None
        ok = self.accepts(answer, bool(req.decision.require_click))
        try:
            if answer is None:
                out.write("  (no answer in time: denied)\n")
            elif not ok:
                out.write("  denied\n")
            out.flush()
        except Exception:
            pass
        return ok


@dataclass
class ScriptedBroker:
    """Answers from a table: rule first, then tool name, then ``default``. Records every request."""
    default: bool = False
    answers: dict = field(default_factory=dict)
    asked: list = field(default_factory=list)

    async def ask(self, req: ConfirmRequest, timeout_s: float = 0) -> bool:
        self.asked.append(req)
        rule = getattr(req.decision, "rule", None)
        if rule in self.answers:
            return bool(self.answers[rule])
        if req.tool in self.answers:
            return bool(self.answers[req.tool])
        return bool(self.default)


# ---------------------------------------------------------------- takeover (Phase 3)

@runtime_checkable
class TakeoverBroker(Protocol):
    async def handoff(self, reason: str, url: str) -> bool: ...   # True: the user handed back; False: cancel/timeout


class TerminalTakeoverBroker:
    """Tells the user on stderr, then waits for Enter on the terminal. 'stop' or a timeout cancels."""

    def __init__(self, cfg: Any = None, *, timeout_s: float | None = None,
                 input_fn: InputFn | None = None, out: TextIO | None = None):
        if timeout_s is None:
            try:
                timeout_s = float((cfg.data.get("browser") or {}).get("takeover_timeout_s", 600))
            except Exception:
                timeout_s = 600.0
        self.timeout_s = float(timeout_s)
        self.input_fn: InputFn = input_fn or _tty_input
        self.out = out

    def render(self, reason: str, url: str) -> str:
        where = f"\n  page: {url}" if url else ""
        return (f"\n── Timmy needs you in the browser window: {reason}.{where}\n"
                f"  Do what the page needs (log in, solve the check), then come back here.\n")

    async def handoff(self, reason: str, url: str) -> bool:
        out = self.out or sys.stderr
        try:
            out.write(self.render(reason, url))
            out.flush()
        except Exception:
            pass
        t = self.timeout_s
        prompt = f"Press Enter when done (or type 'stop') ({int(t)} s): "
        try:
            answer = await asyncio.wait_for(asyncio.to_thread(self.input_fn, prompt, t), t + 1.0)
        except (asyncio.TimeoutError, Exception):
            answer = None
        ok = answer is not None and answer.strip().casefold() not in ("stop", "s", "cancel", "q", "quit", "no", "n")
        try:
            if answer is None:
                out.write("  (no answer in time: Timmy stops here)\n")
            elif not ok:
                out.write("  stopped\n")
            out.flush()
        except Exception:
            pass
        return ok


@dataclass
class ScriptedTakeoverBroker:
    """For tests and evals: hands back (or not) after ``delay_s``. Records (reason, url) in ``.calls``."""
    handback: bool = True
    delay_s: float = 0.0
    calls: list = field(default_factory=list)

    async def handoff(self, reason: str, url: str) -> bool:
        self.calls.append((reason, url))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return bool(self.handback)


__all__ = ["ConfirmRequest", "ConfirmBroker", "TerminalBroker", "ScriptedBroker",
           "TakeoverBroker", "TerminalTakeoverBroker", "ScriptedTakeoverBroker"]
