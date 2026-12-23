"""The front door: one object that takes a request and returns Timmy's reply.

    session = TimmySession(cfg, broker=..., takeover_broker=..., on_event=print)
    reply = await session.handle("open spotify", modality="voice")
    await session.stop()     # kill switch
    await session.close()    # unload models

Flow (docs/phase4-contracts.md §3):
1. Router: chat or tool (`router/`). Emits a `route` event.
2. Chat: the persona model answers (`chat.py`), streamed as `chat_token` events. If it
   hands off (`[[DO]]`, or it claims to have done something), the request goes to the
   tool path and a second `route` event says so.
3. Tool: the agent loop with the router's categories. Its events are forwarded as they
   are (plan, tool_call, decision, confirm, tool_result, needs_user, answer_token, final, …).
4. Escalation: if the agent stops with loop/error, or verified nothing and left
   everything unverified, an `escalation` event is always emitted. With
   `router.escalation.local_big_model` set, the request is retried once on that model.
   Cloud escalation is a stub that raises: it is disabled.

Modality (spec §12): voice -> `spoken=True`; text -> never spoken.

Every model call goes through `MeteredBackend`, which records tokens (llama.cpp
`usage`/`timings`), time, and the manager's budgeted RAM, so `Reply.extra["metrics"]`
says what each request cost. eval/router/bench_compute.py reads it.
"""
from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

from .agent.loop import AgentEvent, FinalAnswer
from .chat import chat_reply
from .quickmath import quick_math
from .router import ALL_CATEGORIES, Route, Router, categories_for


class CloudEscalationDisabled(RuntimeError):
    pass


async def cloud_escalate(*_a: Any, **_k: Any) -> None:
    """Stub: cloud escalation is not implemented and stays off."""
    raise CloudEscalationDisabled("cloud escalation is disabled")


VIA = (None, "phone", "robot")
GUESTS = {"robot": "the robot"}          # the doors a stranger can use: safety/policy.py asks for more there
ASK_AWAY_S = 120.0                       # how long a question waits when you're not at the Mac to see it

@dataclass
class Reply:
    text: str                       # what to show (and, for voice, to say)
    summary: str
    route: Route | None
    final: FinalAnswer | None       # the agent's answer on the tool path
    spoken: bool
    extra: dict = field(default_factory=dict)   # handoff, escalated, metrics


# ---------- metering ----------

class MeteredBackend:
    """Wraps a model backend and records every chat call: model, tokens, ms, budgeted RAM."""

    def __init__(self, inner: Any):
        self.inner = inner
        self.calls: list[dict] = []
        self.manager: Any = None       # set by the session, to snapshot the RAM budget in use

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    @property
    def streams(self) -> bool:
        return getattr(self.inner, "streams", hasattr(self.inner, "chat_stream"))

    def _budget(self) -> tuple[list[str], int | None]:
        m = self.manager
        if m is None:
            return [], None
        try:
            return sorted(m.loaded), int(m.used())
        except Exception:
            return [], None

    def _record(self, model: str, body: dict, r: dict | None, ms: float, stream: bool) -> None:
        u = (r or {}).get("usage") or {}
        t = (r or {}).get("timings") or {}
        loaded, used = self._budget()
        self.calls.append({
            "model": model, "ms": round(ms, 1), "stream": stream,
            "kind": "json" if body.get("response_format") else ("tools" if body.get("tools") else "text"),
            "prompt_tokens": u.get("prompt_tokens", t.get("prompt_n")),
            "completion_tokens": u.get("completion_tokens", t.get("predicted_n")),
            "cached_tokens": t.get("cache_n"),
            "prompt_ms": t.get("prompt_ms"), "predicted_ms": t.get("predicted_ms"),
            "loaded": loaded, "budget_used": used})

    async def chat(self, model: str, body: dict) -> dict:
        t0 = time.monotonic()
        r = await self.inner.chat(model, body)
        self._record(model, body, r, (time.monotonic() - t0) * 1000, False)
        return r

    async def chat_stream(self, model: str, body: dict):
        t0 = time.monotonic()
        last: dict = {}
        async with aclosing(self.inner.chat_stream(model, body)) as chunks:   # a stop closes the request at once
            async for chunk in chunks:
                if chunk.get("usage") or chunk.get("timings"):
                    last = {**last, **{k: chunk[k] for k in ("usage", "timings") if chunk.get(k)}}
                yield chunk
        self._record(model, body, last, (time.monotonic() - t0) * 1000, True)


def summarize_calls(calls: list[dict]) -> dict:
    def tot(k: str) -> int:
        return sum(int(c.get(k) or 0) for c in calls)
    used = [c["budget_used"] for c in calls if c.get("budget_used") is not None]
    return {"model_calls": len(calls), "prompt_tokens": tot("prompt_tokens"),
            "completion_tokens": tot("completion_tokens"), "cached_tokens": tot("cached_tokens"),
            "models_used": sorted({c["model"] for c in calls}),
            "models_loaded": sorted({m for c in calls for m in c.get("loaded") or []}),
            "peak_budget_bytes": max(used) if used else None,
            "model_ms": round(sum(c.get("ms") or 0 for c in calls), 1)}


class _ModelOverride:
    """Manager proxy: the tool role is served by another catalog model (escalation)."""

    def __init__(self, manager: Any, role: str, model: str):
        self._m, self._role, self._model = manager, role, model

    def __getattr__(self, name: str) -> Any:
        return getattr(self._m, name)

    async def ensure(self, role: str) -> str:
        if role == self._role:
            return await self._m.ensure_model(self._model, role)
        return await self._m.ensure(role)


def _construct(cls: Any, cfg: Any, **kw: Any) -> Any:
    from .cli import _construct as c
    return c(cls, cfg, **kw)


# ---------- the session ----------

def _timmy_app_up() -> bool:
    """Is Timmy.app answering on its socket? (Never in tests: they must not reach the user's real app.)"""
    import os
    import socket
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    from .agent.app_cleanup import BRIDGE_SOCK
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            s.connect(BRIDGE_SOCK)
        return True
    except OSError:
        return False


def _lookup_tool(name: str) -> Any:
    """The tool a learned quick answer needs (habits.LOOKUPS)."""
    from .habits import LOOKUPS
    from .tools import ALL_TOOLS
    return None if name not in LOOKUPS else ALL_TOOLS.get(name) or _quick_tool(name)


def _quick_tool(name: str) -> Any:
    """The tool a quick answer needs. calendar_events lives with its skill."""
    if name == "system_info":
        from .tools.system import SystemInfo
        return SystemInfo()
    if name == "applescript":
        from .tools.osa import AppleScript
        return AppleScript()
    try:
        from .skills.activate import _load_python_tool
        from .skills.catalog import load_catalog
        skill = load_catalog().get("calendar")
        if not skill.builtin:
            return None
        return next((t for t in (_load_python_tool(skill, d)() for d in skill.python_tools) if t.name == name), None)
    except Exception:           # a broken skill must not break the run: the agent says what's wrong
        return None


class TimmySession:
    def __init__(self, cfg: Any, *, broker: Any, takeover_broker: Any, on_event: Callable[[Any], None] | None = None,
                 workspace: Path | str | None = None, dry_run: bool = False,
                 # extras beyond the contract (tests, the CLI, the compute bench):
                 backend: Any = None, manager: Any = None, router: Router | None = None, audit: Any = None,
                 policy: Any = None, agent_factory: Callable[..., Any] | None = None, bridge: Any = None,
                 use_bridge: bool = True, allow_categories: set[str] | None = None, step_budget: int = 25,
                 time_budget_s: float = 300, history_turns: int = 6, thinking: bool = False,
                 store: Any = None, habits: Any = None):
        self.cfg = cfg
        self.broker, self.takeover_broker = broker, takeover_broker
        self.on_event = on_event
        self.workspace = Path(workspace or cfg.data["paths"]["workspace"]).expanduser().resolve()
        self.dry_run = dry_run
        self.session_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        if backend is None:
            from .models.llamacpp import LlamaRouterBackend
            backend = LlamaRouterBackend(cfg)
        self.backend = backend if isinstance(backend, MeteredBackend) else MeteredBackend(backend)
        if manager is None:
            from .models.manager import ModelManager
            manager = ModelManager(cfg, self.backend)
        self.manager = manager
        self.backend.manager = manager
        if audit is None:
            from .safety.audit import AuditLog
            audit = AuditLog()
        self.audit = audit
        self._policy = policy
        self.via: str | None = None        # the door the running request came through
        self.router = router or Router(cfg, manager, self.backend, audit=audit, session=self.session_id)
        self.agent_factory = agent_factory
        self._bridge, self.use_bridge = bridge, use_bridge
        self.allow_categories = set(allow_categories) if allow_categories is not None else set(ALL_CATEGORIES)
        self.step_budget, self.time_budget_s, self.thinking = step_budget, time_budget_s, thinking
        self.history: list[dict] = []
        self.history_turns = history_turns
        self.store = store                # recovery.SessionStore: only the app's core has one (D-47)
        self.crashed_in: dict | None = None
        self.habits = None if dry_run else habits      # habits.Habits: quick answers to repeated questions (D-68), same rule
        self._steps: list[dict] = []                   # what the running agent looked up, to learn from
        self._last_habit: str | None = None            # for "forget that quick answer" and "that's wrong"
        if store is not None:
            self.history, self.crashed_in = store.load()
            self.history = self.history[-2 * history_turns:]
        self._task: asyncio.Task | None = None
        self._ctx: Any = None
        self._stopping = False
        self.last_route: Route | None = None
        self.frame_sink: Callable[[bytes, dict], None] | None = None     # the panel's live view (Phase 7)
        from .agent.app_cleanup import AppCleanup
        self.app_cleanup = AppCleanup(cfg, self._emit, audit)      # quit the apps a task opened (D-37)
        from .agent.focus import Focus
        self.focus = Focus(cfg)                                    # Timmy's apps stay in the background (D-39)
        self.app_cleanup.kept = lambda: self.focus.kept
        self._refresh_app_drawers()

    def _refresh_app_drawers(self) -> None:
        """Regenerate the per-app drawers when the installed apps changed (skills/appdrawers.py). Cheap when
        nothing changed (one directory listing); about 8 s the first time."""
        sk = (self.cfg.data.get("skills") or {}) if isinstance(getattr(self.cfg, "data", None), dict) else {}
        if sk.get("app_drawers", True) is False:
            return
        try:
            from .skills.appdrawers import refresh_if_stale
            rep = refresh_if_stale((self.cfg.data.get("paths") or {}).get("home", "~/.timmy"))
            if rep:
                self._emit("app_drawers", **rep)
        except Exception as e:   # drawers are a convenience
            self._emit("error", where="app_drawers", error=repr(e)[:200])

    # ---------- plumbing ----------
    def _emit(self, kind: str, **data: Any) -> None:
        self._forward(AgentEvent(kind, data))

    def _forward(self, ev: Any) -> None:
        if getattr(ev, "kind", None) == "tool_call" and hasattr(self, "app_cleanup"):
            d = getattr(ev, "data", None) or {}
            self.app_cleanup.note_call(str(d.get("tool", "")), d.get("args"))
            self.focus.note_call(str(d.get("tool", "")), d.get("args"))
            if self.store is not None:
                self.store.step(str(d.get("tool", "")))
        elif getattr(ev, "kind", None) == "tool_result" and hasattr(self, "focus"):
            self.focus.after_call()
        if self.habits is not None:
            self._note_step(getattr(ev, "kind", None), getattr(ev, "data", None) or {})
        if getattr(ev, "kind", None) in ("answer_token", "answer_reset"):
            self._answer_shown = ev.kind == "answer_token"
        if self.on_event is None:
            return
        try:
            self.on_event(ev)
        except Exception:   # a broken UI must not break the request
            pass

    @property
    def policy(self) -> Any:
        if self._policy is None:
            from .safety.policy import Policy
            self._policy = _construct(Policy, self.cfg, workspace=self.workspace)
        return self._policy

    def _escalation_cfg(self) -> dict:
        return ((self.cfg.data.get("router") or {}).get("escalation") or {})

    async def _get_bridge(self, categories: set[str]) -> Any:
        if self._bridge is not None or not self.use_bridge:
            return self._bridge
        if "ui" not in categories and not await asyncio.to_thread(_timmy_app_up):
            return None      # not a screen task: use Timmy.app if it's running, but don't launch it
        try:
            from .bridge.client import BridgeClient
            b = _construct(BridgeClient, self.cfg)
            r = b.ensure_running()
            if inspect.isawaitable(r):
                await r
            self._bridge = b
        except Exception as e:   # UI tools then say "bridge not running" themselves
            self._emit("error", where="bridge", error=repr(e)[:200])
        return self._bridge

    async def warm(self) -> bool:
        """Load the tool model early: 49 of 61 real requests needed it, and it takes about 3 s (D-65)."""
        try:
            if not await self.manager.warm("tool"):
                return False
            if self._task is None:      # nothing asked yet: let it read the part of the prompt that never changes
                await self._make_agent(self.manager, ALL_CATEGORIES, None, None).prime()
            return True
        except Exception as e:          # only a head start: the request itself will say what's wrong
            self._emit("error", where="warm", error=repr(e)[:200])
            return False

    def _tool_ctx(self, bridge: Any) -> Any:
        from .tools.base import ToolContext
        if self._ctx is None or self._ctx.bridge is not bridge:
            self._ctx = ToolContext(cfg=self.cfg, policy=self.policy, audit=self.audit, workspace=self.workspace,
                                    dry_run=self.dry_run, bridge=bridge, session=self.session_id)
        ex = getattr(self._ctx, "extras", None)
        if isinstance(ex, dict):
            # Phase 7: browser events go to the UI as session events; frames to the panel if it is watching
            ex["browser_on_event"] = lambda kind, data: self._emit(str(kind), **(data if isinstance(data, dict) else {}))
            ex["browser_on_frame"] = self.frame_sink
            ex["focus"] = self.focus
            self.focus.bridge = bridge
            self.focus.takeover = lambda: bool(getattr(self.browser(), "takeover_active", False))
        return self._ctx

    # ---------- the panel (Phase 7 contract §2) ----------
    def browser(self) -> Any:
        ex = getattr(self._ctx, "extras", None)
        return ex.get("browser") if isinstance(ex, dict) else None

    async def set_frame_sink(self, cb: Callable[[bytes, dict], None] | None) -> bool:
        """Attach/detach the live view. Returns whether a browser is open right now."""
        self.frame_sink = cb
        ex = getattr(self._ctx, "extras", None)
        if isinstance(ex, dict):
            ex["browser_on_frame"] = cb
        b = self.browser()
        if b is not None and getattr(b, "is_open", False):
            await b.set_on_frame(cb)
            return True
        return False

    async def browser_status(self) -> dict:
        b = self.browser()
        if b is None or not getattr(b, "is_open", False):
            return {"open": False, "headless": None, "url": "", "title": "", "tabs": [], "takeover": False,
                    "takeover_reason": ""}
        return await b.status()

    async def take_over(self, reason: str = "") -> bool:
        """The user pressed Take over: the window comes to the front; the agent's next browser action waits."""
        b = self.browser()
        if b is None or not getattr(b, "is_open", False) or b.takeover_active:
            return False
        await b.start_takeover(reason or "you took over from the panel", by="user")
        try:
            self.audit.write(kind="takeover_user", summary=reason or "user took over from the panel",
                             session=self.session_id)
        except Exception:
            pass
        return True

    async def hand_back(self) -> bool:
        b = self.browser()
        if b is None or not b.takeover_active or getattr(b, "takeover_by", "") != "user":
            return False
        await b.end_takeover()
        return True

    # ---------- public API ----------
    async def handle(self, text: str, *, modality: Literal["voice", "text"] = "text",
                     image: Path | None = None, via: str | None = None) -> Reply:
        """``via``: the door it came through, if not this Mac: "phone" (yours, paired) or "robot" (anyone in the room)."""
        if via not in VIA:
            raise ValueError(f"unknown via: {via!r}")
        self._stopping = False
        if via in GUESTS:
            self.policy.guest = GUESTS[via]
        self.via = via
        if self.store is not None:
            self.store.begin(text)
        task = asyncio.ensure_future(self._handle(text, modality, image))
        self._task = task
        try:
            return await task
        except asyncio.CancelledError:
            if not self._stopping:
                raise
            self._emit("final", summary="Stopped.", stopped="user_stop")
            return Reply("Stopped.", "Stopped.", None, None, False, {"stopped": True})
        finally:
            self._task = None
            self.via = None
            if via in GUESTS:
                self.policy.guest = None
            if self.store is not None:
                self.store.end(self.history)

    def forget(self) -> None:
        """The user cleared the conversation: drop it here and on disk."""
        self.history, self.crashed_in = [], None
        if self.store is not None:
            self.store.forget()

    async def stop(self) -> None:
        """Kill switch: cancel the running request at its next await and close the browser."""
        self._stopping = True
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_browser()

    async def shutdown(self) -> None:
        """Stop any running request, close the browser and the bridge, unload every model, stop llama-server."""
        await self.close()

    def status(self) -> dict:
        """For the IPC `status` method: models loaded/RAM, router state, the last route."""
        try:
            models = self.manager.status()
        except Exception as e:
            models = {"error": repr(e)[:200]}
        return {"models": models,
                "router": {"enabled": bool(getattr(self.router, "enabled", False)),
                           "last": self.last_route.as_dict() if self.last_route is not None else None},
                "busy": self._task is not None and not self._task.done(),
                "session": self.session_id, "dry_run": self.dry_run, "workspace": str(self.workspace)}

    async def close(self) -> None:
        """Stop, then unload every model and stop llama-server. The memory comes back first; the rest follows."""
        await self.stop()
        shutdown = getattr(self.manager, "shutdown", None)
        if shutdown:
            await shutdown()
        try:
            await self.app_cleanup.flush_now()     # don't leave the apps a task opened behind (D-37)
        except Exception:
            pass
        close = getattr(self._bridge, "close", None)
        if close:
            try:
                r = close()
                if inspect.isawaitable(r):
                    await r
            except Exception:
                pass

    async def _close_browser(self) -> None:
        ex = getattr(self._ctx, "extras", None)
        if isinstance(ex, dict) and ex.get("browser") is not None:
            b = ex.pop("browser")
            try:
                r = b.close()
                if inspect.isawaitable(r):
                    await r
            except Exception as e:
                self._emit("error", where="browser_close", error=repr(e)[:200])

    # ---------- the request ----------
    def _spoken(self, modality: str) -> bool:
        from .voice.modality import should_speak      # spec §12, one tested place (always_silent, mute)
        return should_speak(modality, self.cfg)

    def _remember(self, user: str, assistant: str) -> None:
        self.history += [{"role": "user", "content": user}, {"role": "assistant", "content": assistant}]
        self.history = self.history[-2 * self.history_turns:]

    async def _handle(self, text: str, modality: str, image: Path | None) -> Reply:
        t0 = time.monotonic()
        first_call = len(self.backend.calls)
        self._answer_shown = False
        last_habit, self._last_habit = self._last_habit, None     # "that's wrong" is about the answer right before it
        sum_ = quick_math(text) if image is None else None
        if sum_:                      # code does sums; the chat model got 17% of 2350 wrong
            route = self.last_route = Route("chat", set(), False, False, 1.0, "rules", "a plain sum, worked out by code", 0.0)
            self._emit("route", **route.as_dict())
            self._emit("chat_token", text=sum_)
            self._remember(text, sum_)
            self._emit("final", summary=sum_, verified=[], not_verified=[], needs_user=None, steps=0, stopped=None, chat=True)
            return Reply(sum_, sum_, route, None, self._spoken(modality),
                         {"handoff": False, "escalated": False, "metrics": self._metrics(first_call, t0)})
        quick = await self._quick_action(text, modality, t0, first_call) if image is None else None
        if quick is None and image is None and self.habits is not None:
            try:
                quick = await self._habit(text, modality, t0, first_call, last_habit)
            except Exception as e:           # only a faster way: the agent still can
                self._emit("error", where="habits", error=repr(e)[:200])
        if quick is not None:
            return quick
        route = await self.router.route(text, has_image=image is not None)
        self.last_route = route
        self._emit("route", **route.as_dict())
        extra: dict[str, Any] = {"handoff": False, "escalated": False}

        if route.route == "chat":
            res = await chat_reply(self.cfg, self.manager, self.backend, text, self.history,
                                   on_token=lambda s: self._emit("chat_token", text=s),
                                   history_turns=self.history_turns,
                                   # a confident chat rule is trusted; only uncertain chat may hand off
                                   allow_handoff=route.source != "rules")
            if not res.handoff:
                self._remember(text, res.text)
                self._emit("final", summary=res.text, verified=[], not_verified=[], needs_user=None, steps=0,
                           stopped=None, chat=True)
                extra["metrics"] = self._metrics(first_call, t0)
                return Reply(res.text, res.text, route, None, self._spoken(modality), extra)
            extra["handoff"] = True
            cats = categories_for(text)
            route = Route("tool", cats, route.needs_vision, route.needs_browser, route.confidence, route.source,
                          f"{route.reason}; chat hand-off: {res.reason}", route.ms, dict(route.extra, handoff=True))
            self.last_route = route
            self._emit("route", **route.as_dict())

        request = text if image is None else f"{text}\n[image attached: {Path(image).expanduser()}]"
        cats = (set(route.categories) or set(ALL_CATEGORIES)) & self.allow_categories
        if image is not None:
            cats |= {"ui"} & self.allow_categories
        self.app_cleanup.begin()            # ~70 ms: which apps are open before the task
        self.focus.begin(text)
        self._steps = []
        try:
            fa = await self._run_agent(request, cats or ({"meta"} & self.allow_categories) or {"meta"})
        finally:
            try:
                await self.focus.finish()   # first: an app left in front would count as the user's
                gone = self.app_cleanup.finish(text)
                if gone:
                    self._emit("apps_to_quit", apps=gone, delay_s=self.app_cleanup.delay_s)
            except Exception as e:
                self._emit("error", where="app_cleanup", error=repr(e)[:200])
        why = self._needs_escalation(fa)
        if why:
            esc = self._escalation_cfg()
            big = esc.get("local_big_model")
            cloud = bool((esc.get("cloud") or {}).get("enabled"))
            self._emit("escalation", reason=why, to=big, attempted=bool(big), cloud="disabled",
                       note=None if big else "no local escalation model is configured")
            if big:
                extra["escalated"] = big
                if self._answer_shown:
                    self._emit("answer_reset", why="trying again with a bigger model")
                fa = await self._run_agent(request, cats, model=big)
            elif cloud:
                try:
                    await cloud_escalate(request)
                except CloudEscalationDisabled as e:
                    self._emit("escalation", reason=str(e), to="cloud", attempted=False, cloud="disabled")
        if image is None and not extra.get("escalated"):       # with a doubt about the words too: what counts is the lookup that ran
            self._learn(text, fa)
        out = fa.summary + (f"\n{fa.needs_user}" if fa.needs_user else "")
        self._remember(text, fa.summary)
        extra["metrics"] = self._metrics(first_call, t0)
        return Reply(out, fa.summary, route, fa, self._spoken(modality), extra)

    async def _quick_action(self, text: str, modality: str, t0: float, first_call: int) -> Reply | None:
        """"Tell Claude to …", "open <a name from Settings>" (D-61) and everyday questions like "what do I have next?"
        (quickanswer.py, D-65) need no model: the user's own words say it all.
        Same policy, same log as any other step. If the policy wants to ask, or it fails, the agent does it."""
        from . import quickanswer
        from .defaults import Defaults, for_claude
        from .tools.claude import TellClaude
        from .tools.system import OpenApp
        if "os" not in self.allow_categories:
            return None
        msg, answer, bridge = for_claude(text), None, self._bridge
        mine = Defaults.load(getattr(self.cfg, "home", None))
        if not msg:
            answer = quickanswer.understand(text, homework=mine.calendar == "ledger")
        if answer is not None and not answer.tool:         # the clock is enough
            said = quickanswer.say(answer)
            self.last_route = route = Route("chat", set(), False, False, 1.0, "rules", "one clear question, no model needed", 0.0)
            self._emit("route", **route.as_dict())
            self._remember(text, said)
            self._emit("final", summary=said, verified=[], not_verified=[], needs_user=None, steps=0, stopped=None, chat=True)
            return Reply(said, said, route, None, self._spoken(modality),
                         {"handoff": False, "escalated": False, "metrics": self._metrics(first_call, t0)})
        if answer is not None:
            tool, args = _quick_tool(answer.tool), dict(answer.args)
            if tool is None:
                return None
            bridge = await self._get_bridge({"os"})
        elif msg:
            tool, args = TellClaude(), {"text": msg[0], **({"where": msg[1]} if msg[1] else {})}
        else:
            name = mine.opens(text)
            if name is None:
                return None
            tool, args = OpenApp(), {"name": name}
        res = await self._one_step(tool, args, bridge, text)
        if res is None:
            return None
        said = (quickanswer.say(answer, res.output, res.data) if answer is not None else res.output) if res.ok else None
        if said is None:
            return None
        return self._quick_reply(text, said, "one clear action, no model needed", modality, t0, first_call)

    async def _one_step(self, tool: Any, args: dict, bridge: Any, text: str, *, only_reading: bool = False) -> Any:
        """One tool, without the agent: the same policy and the same log. None if the policy wants to ask, or says no."""
        from .safety.policy import Action, Proposal
        ctx = self._tool_ctx(bridge)
        try:
            hint = tool.tier_hint(args, ctx)
            d = self.policy.decide(Proposal(tool=tool.name, args=args, tier_hint=hint, user_text=text))
        except Exception as e:
            self._emit("error", where="quick_action", error=repr(e)[:200])
            return None
        if d.action != Action.ALLOW or (only_reading and int(d.tier) != 0):
            return None
        self.focus.begin(text)
        cid = f"call_quick_{uuid.uuid4().hex[:8]}"
        self.audit.write(kind="call", call_id=cid, tool=tool.name, args=args, tier=int(d.tier), decision="allow",
                         rule=d.rule, dry_run=self.dry_run, session=self.session_id)
        self._emit("tool_call", id=cid, tool=tool.name, args=args, plain=tool.plain(args))
        res = await tool.run(args, ctx)
        self.audit.write(kind="result", call_id=cid, tool=tool.name, ok=res.ok, summary=res.output[:300],
                         session=self.session_id)
        self._emit("tool_result", id=cid, tool=tool.name, ok=res.ok, output=res.output[:500], untrusted=False)
        return res

    def _quick_reply(self, text: str, said: str, why: str, modality: str, t0: float, first_call: int, *, note: str = "", steps: int = 1) -> Reply:
        route = self.last_route = Route("tool", {"os"}, False, False, 1.0, "rules", why, 0.0)
        self._emit("route", **route.as_dict())
        self._remember(text, said)
        said += note
        self._emit("final", summary=said, verified=[], not_verified=[], needs_user=None, steps=steps, stopped=None)
        return Reply(said, said, route, None, self._spoken(modality),
                     {"handoff": False, "escalated": False, "metrics": self._metrics(first_call, t0)})

    # ---------- questions that keep coming back (habits.py, D-68) ----------
    def _note_step(self, kind: str | None, d: dict) -> None:
        if kind == "tool_call":
            self._steps.append({"id": d.get("id"), "tool": str(d.get("tool", "")), "args": dict(d.get("args") or {})})
        elif kind in ("decision", "tool_result"):
            s = next((s for s in reversed(self._steps) if s["id"] == d.get("id")), None)
            if s is not None:
                s.update({k: d[k] for k in ("action", "tier", "ok") if k in d})

    def _learn(self, text: str, fa: FinalAnswer) -> None:
        if self.habits is None:
            return
        from . import habits
        try:
            look = None
            if fa.stopped is None and not fa.refused and not fa.needs_user:
                look = habits.lookup_in(self._steps, text)
                tool = _lookup_tool(look[0]) if look else None
                look = (look[0], habits.tidy(tool, look[1], self.workspace)) if tool is not None else None
            if self.habits.learn(text, look):
                self._emit("quick_answer_made", question=text, tool=look[0])
        except Exception as e:               # learning must not spoil an answer the user already has
            self._emit("error", where="habits", error=repr(e)[:200])

    async def _habit(self, text: str, modality: str, t0: float, first_call: int, last: str | None = None) -> Reply | None:
        """A question asked often enough that the lookup is known: run it, say the result. None: the agent does it."""
        from . import habits
        from .chat import claims_action, strip_think
        from .cli import chat_body
        from .safety.untrusted import looks_like_injection
        t = habits._plain(text)
        if habits.LIST.fullmatch(t) or habits.FORGET_ALL.fullmatch(t) or habits.FORGET_ONE.fullmatch(t):
            if self.via in GUESTS:
                said = "That's between me and the person whose Mac this is. Ask me there."
            elif habits.LIST.fullmatch(t):
                made = [f"“{m['example']}”" for m in self.habits.all().values()]
                said = f"I have quick answers for: {', '.join(made)}." if made else "None yet. Ask me the same thing a few times and I'll make one."
            elif habits.FORGET_ALL.fullmatch(t):
                n = self.habits.forget()
                said = f"Forgotten: {n} quick answer{'s' * (n != 1)}, and which questions you've asked."
            elif last and self.habits.forget(last):
                said = "Forgotten. I'll think that one through again."
            else:
                said = "There's no quick answer from just now to forget. “Forget all quick answers” clears them all."
            return self._quick_reply(text, said, "about quick answers", modality, t0, first_call, steps=0)
        if last and habits.WRONG.match(t):
            self.habits.forget(last)         # and the agent has another look, with the conversation in front of it
            return None
        m = self.habits.match(text)
        tool = _lookup_tool(m["tool"]) if m else None
        if tool is None or not {tool.category, "os"} & self.allow_categories:
            return None
        bridge = await self._get_bridge({"os"})
        res = await self._one_step(tool, dict(m["args"]), bridge, text, only_reading=True)
        said = None
        if res is not None and res.ok and 0 < len(res.output) <= habits.MAX_OUTPUT and not looks_like_injection(res.output):
            said = self.habits.same_as_before(m, res.output)
            if said is None:
                model = await self.manager.ensure("tool")
                body = chat_body(self.cfg, model, habits.messages(text, res.output, datetime.now()), False, max_tokens=160)
                async with self.manager.use(model):
                    r = await self.backend.chat(model, body)
                a = strip_think(((r.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                said = a if habits.holds_up(a, res.output, text) and not claims_action(a) else None
        if said is None:
            self.habits.missed(m)
            return None
        first = self.habits.worked(m, res.output, said)
        self._last_habit = m["id"]
        note = "\n\nYou ask this a lot, so I looked it up directly. If you'd rather I think it through, say “forget that quick answer”." if first else ""
        return self._quick_reply(text, said, "you ask this often: straight to the lookup", modality, t0, first_call, note=note)

    @staticmethod
    def _needs_escalation(fa: FinalAnswer) -> str | None:
        if fa.refused:                   # a no is an answer, not a failure for a bigger model to try again
            return None
        if fa.stopped in ("loop", "error"):
            return f"the agent stopped ({fa.stopped})"
        if fa.stopped is None and not fa.verified and fa.not_verified and not fa.needs_user:
            return "nothing in the answer was verified"
        return None

    async def _run_agent(self, request: str, categories: set[str], model: str | None = None) -> FinalAnswer:
        bridge = await self._get_bridge(categories)
        manager = self.manager if model is None else _ModelOverride(self.manager, "tool", model)
        return await self._make_agent(manager, categories, self._tool_ctx(bridge), bridge).run(request)

    def _make_agent(self, manager: Any, categories: set[str], ctx: Any, bridge: Any) -> Any:
        kw = dict(policy=self.policy, audit=self.audit, broker=self.broker, workspace=self.workspace,
                  dry_run=self.dry_run, on_event=self._forward, categories=set(categories),
                  step_budget=self.step_budget, time_budget_s=self.time_budget_s, thinking=self.thinking,
                  tool_ctx=ctx, bridge=bridge, session=self.session_id, takeover_broker=self.takeover_broker)
        if self.agent_factory is not None:
            agent = self.agent_factory(self.cfg, self.backend, manager, **kw)
        else:
            from .agent.loop import Agent
            agent = Agent(self.cfg, self.backend, manager, **kw)
        if self.via:
            agent.confirm_timeout_s = max(agent.confirm_timeout_s, ASK_AWAY_S)
        return agent

    def _metrics(self, first_call: int, t0: float) -> dict:
        m = summarize_calls(self.backend.calls[first_call:])
        m["wall_ms"] = round((time.monotonic() - t0) * 1000, 1)
        try:
            m["loaded_after"] = sorted(self.manager.loaded)
            m["budget_after_bytes"] = int(self.manager.used())
        except Exception:
            pass
        return m
