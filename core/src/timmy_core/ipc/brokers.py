"""Phase 2/3 broker protocols implemented over the IPC socket.

``IpcBroker`` is a ``ConfirmBroker``: ``ask`` pushes a ``confirm`` event to every
client and waits for a ``confirm_reply``. No answer before the timeout, a
``stop``, or a shutdown all mean **no**, like ``TerminalBroker``.

``IpcTakeoverBroker`` is a ``TakeoverBroker``: ``handoff`` pushes a
``takeover_request`` event and waits for ``takeover_done``. A timeout (default
600 s, ``browser.takeover_timeout_s``), ``cancel: true``, ``stop`` or a shutdown
all mean the user did not hand back.

Each question also ends with a ``confirm_closed`` / ``takeover_closed`` event so
every connected UI can dismiss its dialog, whoever answered.
"""
from __future__ import annotations

from ..safety.remembered import rememberable

import asyncio
from typing import TYPE_CHECKING, Any

from ..safety.confirm import ConfirmRequest

if TYPE_CHECKING:  # pragma: no cover
    from .server import IpcServer


def _summarise_args(args: dict) -> dict:
    """Arguments as the UI should show them: redacted and cut short."""
    try:
        from ..safety.audit import redact
    except Exception:  # pragma: no cover
        def redact(s: str) -> str:
            return s
    out = {}
    for k, v in (args or {}).items():
        if str(k).startswith("_"):
            continue
        s = v if isinstance(v, str) else repr(v)
        s = redact(" ".join(str(s).split()))
        out[str(k)] = s if len(s) <= 300 else s[:300] + "…"
    return out


MAX_SHOWN = 6000
_WHOLE = {"run_shell": "command", "applescript": "script", "input_type": "text", "ui_act": "value"}


def exact_text(req: ConfirmRequest) -> str:
    """What the card shows. `plain` is one short line; you approve the whole command, so the whole command is there."""
    plain = str(req.plain or "")
    text = str((req.args or {}).get(_WHOLE.get(req.tool, "")) or "")
    if not text or text in plain:
        return plain
    if len(text) > MAX_SHOWN:
        text = text[:MAX_SHOWN] + f"\n[… {len(text) - MAX_SHOWN} more characters not shown]"
    try:
        from ..safety.audit import redact
        text = redact(text)
    except Exception:  # pragma: no cover
        pass
    return f"{plain}\n\n{text}"


def confirm_event_data(req: ConfirmRequest) -> dict[str, Any]:
    d = req.decision
    return {
        "plain": exact_text(req),
        "tier": int(getattr(d, "tier", 2)),
        "require_click": bool(getattr(d, "require_click", False)),
        "always_ask": bool(getattr(d, "always_ask", False)),
        "source": req.source,
        "tool": req.tool,
        "args": _summarise_args(req.args),
        "reason": getattr(d, "reason", ""),
        "rule": getattr(d, "rule", ""),
        # the card may offer "Always allow" (never Tier 3, never after untrusted content: safety/remembered.py)
        "rememberable": rememberable(str(getattr(d, "rule", "") or ""), int(getattr(d, "tier", 2)),
                                     require_click=bool(getattr(d, "require_click", False)),
                                     after_untrusted=bool(req.source)),
    }


class IpcBroker:
    """ConfirmBroker over the socket. ``timeout_s`` is the default when ``ask`` gets none."""

    def __init__(self, server: IpcServer, *, timeout_s: float = 20.0):
        self.server = server
        self.timeout_s = float(timeout_s)
        self.asked: list[tuple[ConfirmRequest, bool, str]] = []    # (request, allowed, how), for tests/debugging

    async def ask(self, req: ConfirmRequest, timeout_s: float | None = None) -> bool:
        t = self.timeout_s if timeout_s is None or timeout_s <= 0 else float(timeout_s)
        p = self.server.open_question("confirm", "confirm", confirm_event_data(req), t)
        allow, how = False, "timeout"
        try:
            value = await asyncio.wait_for(asyncio.shield(p.future), t)
            if value is None:
                how = "stopped"
            else:
                allow, how = bool(value), "answered"
        except TimeoutError:
            allow, how = False, "timeout"
        except asyncio.CancelledError:
            how = "stopped"
            raise
        finally:
            self.asked.append((req, allow, how))
            self.server.close_question(p, allow=allow, by=how)
        return allow


class IpcTakeoverBroker:
    """TakeoverBroker over the socket: True when a client sends ``takeover_done`` without ``cancel``."""

    def __init__(self, server: IpcServer, *, timeout_s: float = 600.0):
        self.server = server
        self.timeout_s = float(timeout_s)
        self.calls: list[tuple[str, str, bool, str]] = []

    async def handoff(self, reason: str, url: str) -> bool:
        t = self.timeout_s
        p = self.server.open_question("takeover", "takeover_request", {"reason": reason, "url": url}, t)
        handed_back, how = False, "timeout"
        try:
            value = await asyncio.wait_for(asyncio.shield(p.future), t)
            if value is None:
                how = "stopped"
            else:
                handed_back = bool(value)
                how = "handed_back" if handed_back else "cancelled"
        except TimeoutError:
            handed_back, how = False, "timeout"
        except asyncio.CancelledError:
            how = "stopped"
            raise
        finally:
            self.calls.append((reason, url, handed_back, how))
            self.server.close_question(p, handed_back=handed_back, by=how)
        return handed_back


__all__ = ["IpcBroker", "IpcTakeoverBroker", "confirm_event_data"]
