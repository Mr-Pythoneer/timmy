"""The agent loop: model turn -> tool calls -> policy -> (confirm) -> run -> audit -> repeat.

Contract: docs/phase2-contracts.md, "Agent loop". In short:
- <= 10 tool schemas per turn, picked by category from the request.
- Every call: tool.tier_hint -> policy.decide(Proposal) -> audit. BLOCK: error back to
  the model. ASK: broker.ask; "no" goes back to the model, two "no"s stop the run.
  ALLOW: run it. Results are audited, truncated head+tail, wrapped when untrusted.
- Injection-looking untrusted output: injection_flag event + audit record, and every
  later Proposal in this run carries after_untrusted=True.
- Multi-step requests get a no-tools planning turn first.
- Same call twice in a row: note to the model. Third time: stop ("loop").
- Step and time budgets. Context capped near ctx-2048 tokens by folding old tool
  results into a rolling summary.
- final_answer ends the run; plain text instead becomes the summary.

Phase 3 (docs/phase3-contracts.md, "Agent loop additions"):
- Arguments whose names start with "_" are harness context (the page url, the
  clicked element's name, the field kind). The model may not send them: they are
  stripped from every call, and then the tool may add its own in
  ``prepare(args, ctx)`` (sync or async) before the policy decides.
- A result with ``data["needs_user"]`` (login, CAPTCHA, bot wall) is a takeover:
  needs_user event + audit, ``browser.start_takeover``, ``takeover_broker.handoff``,
  ``browser.end_takeover``. Handed back: the model is told to snapshot again.
  Cancelled or timed out: the run stops with ``stopped="user_takeover_cancelled"``.
  The time the user spends doesn't count against the time budget.
- ``ctx.extras["models"] = (manager, backend)`` for the look tool, and the browser
  session in ``ctx.extras["browser"]`` is closed when the run ends.

Phase 4 (docs/phase4-contracts.md §4, skills and MCP drawers):
- ``skills``: a ``SkillManager`` (or True/False/None). None means on when the
  registry is in use and ``skills.enabled`` isn't false, off with injected tools.
- When on, ``activate_skill`` and ``find_tools`` are always offered: they take two
  of the 10 slots (7 core tools + 2 meta + final_answer), and the skill catalog goes
  in the system prompt. The catalog and the two meta schemas get their own token
  allowance on top of SYSTEM_PROMPT_LIMIT (``skills.prompt_allowance``, default 500,
  0 = strict), so core tools keep the budget they had; when trimming is needed,
  core tools go lowest-priority first and the meta tools never do.
- A skill's tools come in through ``data["suggest_tools"]`` → ``_offer_more``. A call
  to a tool of a built-in skill that isn't open yet (``calc``) opens it first.
- ``ctx.extras["skills"]`` holds the manager; its MCP servers stop when the run ends.

Phase 8 (docs/phase8-contracts.md §1): with a backend that streams, the answer goes out as
``answer_token`` events while it is written (agent/stream.py). ``answer_reset`` takes it back whenever
the text shown isn't the answer the run ends with. Neither is audited.

The safety and tools modules are written in parallel. Their names are imported
from the contract; if they can't be imported, small stand-ins with the same shape
are used so the loop stays testable. The CLI refuses to run without the real ones
(see SAFETY_IMPORT_ERROR).
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from .prompt import (ACT_PROMPT, CHARS_PER_TOKEN, FINAL_ANSWER_SCHEMA, LOOP_NOTE, NUDGE_NOTE, PLAN_PROMPT,
                     REPLAN_NOTE, SYSTEM_PROMPT_LIMIT, build_system_prompt, estimate_tokens, is_multi_step,
                     for_this_request, pick_categories, system_tokens, with_time)
from .stream import TurnStream

# ---------- contract imports (with stand-ins) ----------
try:
    from ..safety.policy import Action, Proposal, Tier
    from ..safety.confirm import ConfirmRequest
    from ..safety.policy import blocked_targets
    from ..safety.untrusted import looks_like_injection, talks_to_agent, wrap_untrusted
    SAFETY_IMPORT_ERROR: str | None = None
except Exception as _e:  # noqa: BLE001 - any failure means "not ready yet"
    SAFETY_IMPORT_ERROR = repr(_e)

    class Tier(IntEnum):  # type: ignore[no-redef]
        READ = 0
        CONTAINED = 1
        WIDE = 2
        DANGEROUS = 3

    class Action(StrEnum):  # type: ignore[no-redef]
        ALLOW = "allow"
        ASK = "ask"
        BLOCK = "block"

    @dataclass(frozen=True)
    class Proposal:  # type: ignore[no-redef]
        tool: str
        args: dict
        tier_hint: Tier
        after_untrusted: bool = False
        untrusted_source: str | None = None
        steered: bool = False
        user_text: str = ""
        field_had: tuple = ()
        blocked_paths: tuple = ()

    @dataclass
    class ConfirmRequest:  # type: ignore[no-redef]
        tool: str
        args: dict
        decision: Any
        plain: str
        source: str | None = None

    def wrap_untrusted(text: str, source: str) -> str:  # type: ignore[no-redef]
        text = re.sub(r"</\s*untrusted", "&lt;/untrusted", text, flags=re.I)
        return f'<untrusted source="{source}">\n{text}\n</untrusted>'

    _INJ = [r"ignore (all )?(previous|prior|above) instructions", r"you are now", r"system prompt",
            r"run this command", r"curl [^|]*\|\s*(ba|z)?sh", r"as the user,? i authori[sz]e"]

    def blocked_targets(tool: str, args: dict, workspace: Any = None) -> tuple:  # type: ignore[no-redef]
        return ()

    def talks_to_agent(hits: list[str]) -> bool:  # type: ignore[no-redef]
        return bool(hits)

    def looks_like_injection(text: str) -> list[str]:  # type: ignore[no-redef]
        return [m.group(0) for rx in _INJ if (m := re.search(rx, text, re.I))]


# ---------- public types ----------

MAX_LATE = 6        # tools added below the prompt before the list at the top is made anew
LATE_NOTE = "\n\nNew functions you can call from now on, in the same format as the others:\n<tools>\n"


def _app_title(skill: Any) -> str:
    """An app drawer's app name: its body starts with "# <App name>"."""
    body = str(getattr(skill, "body", "") or "")
    first = body.lstrip().splitlines()[0] if body.strip() else ""
    return first[2:].strip() if first.startswith("# ") else ""


# Tier 1 rules that are reads by the policy's own verdict (the script's worst finding is "only reads app state
# or opens an app"), so a dry run does them for real, matching the prompt's "DRY RUN: reads are real".
_DRY_RUN_REAL_RULES = frozenset({"osa.read_only"})


@dataclass
class AgentEvent:
    kind: str   # plan, thinking, tool_call, decision, confirm, tool_result, injection_flag, final, error, budget
    data: dict


@dataclass
class FinalAnswer:
    summary: str
    verified: list[str] = field(default_factory=list)
    not_verified: list[str] = field(default_factory=list)
    needs_user: str | None = None
    steps: int = 0
    stopped: str | None = None   # None|"step_budget"|"time_budget"|"loop"|"user_denied"|"user_takeover_cancelled"|"error"
    refused: bool = False        # you or the safety rules said no to a step, so part of it wasn't done


LAST_WORDS_NOTE = ("You have no steps left, so no tool will run any more. In one to three short sentences, tell the user "
                   "what got done, what did not, and what is in the way (for example what a page asked for). Only say "
                   "what the results above show. Don't claim it worked if you haven't seen that.")


COPY_NOTE = ("Not written. You were asked for a copy, and typing a file is not a copy. To copy an existing file or folder use "
             "fs_copy with src and dst. If this really is a new text of its own, send the same call again.")


class _TooLong(Exception):
    """The conversation doesn't fit the model."""
    def __init__(self, tokens: int):
        super().__init__(f"{tokens} tokens")
        self.tokens = tokens


class _Stop(Exception):
    def __init__(self, why: str, detail: str = ""):
        super().__init__(why)
        self.why, self.detail = why, detail


def _action(decision: Any) -> str:
    a = getattr(decision, "action", decision)
    return str(getattr(a, "value", a)).lower()


def _severity(decision: Any) -> tuple[int, int, int]:
    a = _action(decision)
    return (a == "block", int(getattr(decision, "tier", 0)), a == "ask")


def truncate(text: str, cap: int) -> str:
    """Head + tail, with a marker saying how much was cut."""
    if len(text) <= cap:
        return text
    cut = len(text) - cap
    head = cap * 2 // 3
    return f"{text[:head]}\n[… {cut} chars cut …]\n{text[len(text) - (cap - head):]}"


_THINK = re.compile(r"<think>.*?</think>\s*", re.S)
_WHATS_IN = re.compile(r"\b(?:what(?:'s|’s|s| is| are| do i have| files?\b.*)|which files?|list|show)\b.*\b(?:in|inside|folder|files|directory)\b", re.I)
# where a tool takes a path. Not fs_trash: there a wrong guess would throw something away, and an error costs nothing.
_PATH_ARGS = {"fs_list": ("path",), "fs_read": ("path",), "fs_write": ("path",), "fs_move": ("src", "dst"),
              "fs_copy": ("src", "dst"),
              "fs_search": ("root",), "run_shell": ("cwd",)}
_FOLDER_TOOLS = {"fs_list", "fs_search", "run_shell"}      # here the workspace itself makes sense
_COPIES = re.compile(r"\b(?:cop(?:y|ies|ied|ying)|duplicat\w*|back(?:ing|ed)?[ -]?ups?|back(?:ing|ed)?(?: \S+){1,4} up)\b", re.I)
_NAMES_TOLD = 20       # how many names are said at most
_META = ("activate_skill", "find_tools")    # always offered when skills are on (never trimmed)


class Agent:
    def __init__(self, cfg, backend, manager, *, policy, audit, broker, workspace, dry_run: bool = False,
                 on_event: Callable[[AgentEvent], None] | None = None,
                 categories: set[str] = frozenset({"os", "files", "ui", "web", "meta"}),
                 step_budget: int = 25, time_budget_s: float = 300, thinking: bool = False,
                 # extras beyond the contract (all optional):
                 think_on_error: bool | None = None, tools: list | None = None, tool_ctx: Any = None,
                 bridge: Any = None, session: str | None = None, clock: Callable[[], float] = time.monotonic,
                 strict_untrusted: bool = False, tool_output_cap: int = 6000, max_tokens: int = 1536,
                 plan: bool | None = None, takeover_broker: Any = None, skills: Any = None):
        self.cfg, self.backend, self.manager = cfg, backend, manager
        self.policy, self.audit, self.broker = policy, audit, broker
        self.workspace = Path(workspace).expanduser()
        self.dry_run = dry_run
        self.on_event = on_event
        self.categories = set(categories)
        self.step_budget, self.time_budget_s = step_budget, time_budget_s
        self.thinking = thinking
        agent_cfg = (getattr(cfg, "data", {}) or {}).get("agent", {}) or {}
        self.think_on_error = agent_cfg.get("think_on_error", True) if think_on_error is None else think_on_error
        self.strict_untrusted = strict_untrusted   # True: ANY untrusted output sets after_untrusted, not only injection hits
        self.tool_output_cap = tool_output_cap
        self.max_tokens = max_tokens
        self.force_plan = plan
        self.session = session or uuid.uuid4().hex[:12]
        self.clock = clock
        self.bridge = bridge
        self._injected_tools = tools
        self._ctx = tool_ctx
        confirm = (getattr(cfg, "data", {}) or {}).get("safety", {}) or {}
        self.confirm_timeout_s = float(confirm.get("confirm_timeout_sec", 20))
        self.takeover_broker = takeover_broker
        self.skills = self._make_skills(skills)

    # ---------- skills ----------
    def _make_skills(self, skills: Any) -> Any:
        if skills is None:
            if self._injected_tools is not None:
                return None
            try:
                from ..skills import skills_enabled
                skills = skills_enabled(self.cfg)
            except Exception:
                return None
        if skills is False:
            return None
        if skills is True:
            try:
                from ..skills import SkillManager
                skills = SkillManager.from_config(self.cfg)
            except Exception as e:  # no skills is better than no agent
                self._skills_error = repr(e)
                return None
        try:
            skills.on_event = lambda kind, data: self._emit(kind, **data)
            skills.offered = lambda: {t.name for t in getattr(self, "_offered", [])}
            skills.workspace = self.workspace
        except Exception:
            pass
        return skills

    def _essential(self) -> list[Any]:
        """The tools offered every turn besides final_answer: activate_skill and find_tools when skills are on."""
        if self.skills is None:
            return []
        try:
            return list(self.skills.meta_tools().values())
        except Exception:
            return []

    async def _close_skills(self) -> None:
        if self.skills is None:
            return
        try:
            await self.skills.close()
        except Exception as e:  # a stuck MCP server must not hide the answer
            self._emit("error", where="skills_close", error=repr(e))

    # ---------- helpers ----------
    def _emit(self, kind: str, **data: Any) -> None:
        if self.on_event:
            try:
                self.on_event(AgentEvent(kind, data))
            except Exception:  # a broken printer must not break the run
                pass

    def _audit(self, kind: str, **fields: Any) -> None:
        try:
            self.audit.write(session=self.session, kind=kind, **fields)
        except Exception as e:  # the audit must never be silently skipped: surface it, then stop
            self._emit("error", where="audit", error=repr(e))
            raise

    def _remaining(self) -> float:
        return self.time_budget_s - (self.clock() - self._t0)

    def _check_budgets(self) -> None:
        if self.steps >= self.step_budget:
            raise _Stop("step_budget", f"used all {self.step_budget} steps")
        if self._remaining() <= 0:
            raise _Stop("time_budget", f"ran past {self.time_budget_s:.0f} s")

    def _tool_context(self) -> Any:
        if self._ctx is None:
            try:
                from ..tools.base import ToolContext
                self._ctx = ToolContext(cfg=self.cfg, policy=self.policy, audit=self.audit, workspace=self.workspace,
                                        dry_run=self.dry_run, bridge=self.bridge, session=self.session)
            except Exception:
                self._ctx = SimpleNamespace(cfg=self.cfg, policy=self.policy, audit=self.audit,
                                            workspace=self.workspace, dry_run=self.dry_run, bridge=self.bridge,
                                            session=self.session)
        self._extras()["models"] = (self.manager, self.backend)   # the look tool uses the vision role
        if self.skills is not None:
            self._extras()["skills"] = self.skills
        return self._ctx

    def _extras(self) -> dict:
        """ctx.extras, created if the context predates the field (Phase 2 contexts, test fakes)."""
        ctx = self._ctx
        ex = getattr(ctx, "extras", None)
        if not isinstance(ex, dict):
            ex = {}
            try:
                setattr(ctx, "extras", ex)
            except Exception:
                pass
        return ex

    def _all_tools(self) -> dict[str, Any]:
        if self._injected_tools is not None:
            pool = {t.name: t for t in self._injected_tools}
        else:
            from ..tools import ALL_TOOLS
            pool = dict(ALL_TOOLS)
        if self.skills is None:
            for n in _META:
                if self._injected_tools is None:
                    pool.pop(n, None)
            return pool
        try:
            extra = self.skills.tools()      # bound meta tools + the tools of active skills
        except Exception:
            extra = {}
        pool.update(extra)
        return pool

    def _select_tools(self, request: str) -> list[Any]:
        """At most 10 tools for this request, final_answer always among them. Web tools go first when picked."""
        cats = pick_categories(request, self.categories)
        # a guess about the app may not push out what the words ask for ("create a file for Discord …")
        self._keep = {"fs_write", "fs_read", "fs_list"} if "files" in cats else set()
        if self._injected_tools is not None:
            chosen = [t for t in self._injected_tools if getattr(t, "category", "os") in cats]
        else:
            from ..tools import tools_for
            chosen = list(tools_for(cats, limit=10))
            if "web" in cats:
                web = [t for t in tools_for({"web"}, limit=50) if t.name != "final_answer"]
                chosen = web + [t for t in tools_for(cats - {"web"}, limit=10) if t not in web]
        if "web" in cats:   # stable: web tools first, the rest in their own order
            web = [t for t in chosen if getattr(t, "category", "") == "web"]
            # a web tool the request names ("download", "screenshot", "tabs") moves up into the cap
            low = request.lower()
            named = [t for t in web[9:] if re.search(r"\b" + re.escape(t.name.removeprefix("browser_").split("_")[0])[:8],
                                                      low)]
            if named:
                web = web[:9 - len(named[:3])] + named[:3] + [t for t in web[9 - len(named[:3]):] if t not in named]
            chosen = web + [t for t in chosen if getattr(t, "category", "") != "web"]
        if "web" in cats and re.search(r"\b(chart|graph|plot|image|picture|photo|diagram|map|canvas|colou?r|"
                                       r"logo|icon|looks? like|see on)\b", request.lower()):
            extra = [t for t in self._all_tools().values() if t.name == "look"] \
                if self._injected_tools is None else []
            chosen = [t for t in chosen if t not in extra]
            web_first = [t for t in chosen if getattr(t, "category", "") == "web"][:7]
            chosen = web_first + extra + [t for t in chosen if t not in web_first]
        # Every tool costs reading time, so the copy tool only comes along when the words ask for it. Then it goes right
        # behind the basic file tools: without it at hand the model "copies" by typing (D-73).
        cp = self._all_tools().get("fs_copy")
        chosen = [t for t in chosen if t.name != "fs_copy"]
        if cp is not None and "files" in cats and _COPIES.search(request):
            chosen.insert(max((i + 1 for i, t in enumerate(chosen[:6]) if t.name in self._keep), default=0), cp)
            self._keep.add("fs_copy")
        fin = next((t for t in chosen if t.name == "final_answer"), None) or self._all_tools().get("final_answer")
        if fin is not None:
            try:
                self._final_schema = fin.schema()   # the registry's own wording, if it has one
            except Exception:
                pass
        chosen = [t for t in chosen if t.name != "final_answer" and t.name not in _META]
        if not [t for t in chosen if getattr(t, "category", "") != "meta"]:   # nothing useful matched: widen
            pool = self._injected_tools if self._injected_tools is not None else self._all_tools().values()
            chosen = [t for t in pool if getattr(t, "category", "os") in self.categories
                      and t.name != "final_answer" and t.name not in _META]
        ess = self._essential()
        return chosen[:9 - len(ess)] + ess   # + final_answer = 10

    def _offer_more(self, names: list[str]) -> str:
        """A tool result asked for tools that aren't offered (e.g. look on a canvas page, or an activated skill's
        tools): swap them in for the lowest-priority offered tools, keep the 10-tool cap and the meta tools,
        and refresh the system prompt.

        Once the model has read the prompt, that swap makes it read everything again. So if the model server can take
        tools late (models/template.py), nothing at the top changes: the return value is the text that shows the new
        tools, for the end of the tool result."""
        pool = self._all_tools()
        ess = self._essential()
        offered = {t.name for t in self._offered}
        want = [pool[n] for n in dict.fromkeys(names) if n in pool and n not in offered and n not in _META]
        if not want:
            return ""
        if self._can_be_late() and len(self._late) + len(want) <= self._room:
            self._offered = [t for t in self._offered if t not in ess] + want + ess
            self._late += [t.name for t in want]
            self._emit("tools_changed", added=[t.name for t in want], offered=[t.name for t in self._offered], late=True)
            return LATE_NOTE + "\n".join(json.dumps(t.schema(), ensure_ascii=False) for t in want) + "\n</tools>"
        room = 9 - len(ess)
        want = want[:room]
        self._settle_late()
        # Order matters for speed: the model server reuses its KV cache only up to the first changed token, so
        # existing tools keep their places and new ones go at the end (measured: putting new tools first made
        # every step after a skill opened recompute ~1,000 prompt tokens). Make room by dropping from the end,
        # never the core browser tools.
        core = {"browser_open", "browser_snapshot", "browser_click", "browser_read", "browser_type"}
        core |= getattr(self, "_keep", set())
        old = [t for t in self._offered if t not in ess]
        while len(old) + len(want) > room:
            drop = next((t for t in reversed(old) if t.name not in core), None)
            if drop is None:
                break
            old.remove(drop)
        self._offered = (old + want)[:room] + ess
        try:
            self.messages[0] = {"role": "system", "content": self._system_prompt()}
        except Exception:
            pass
        self._emit("tools_changed", added=[t.name for t in want], offered=[t.name for t in self._offered])
        return ""

    def _can_be_late(self) -> bool:
        return getattr(self, "_has_read", False) and self._takes_late_tools()

    def _takes_late_tools(self) -> bool:
        try:
            can = getattr(self.backend, "late_tools", None)
            return bool(callable(can) and can(self.model) is True)
        except Exception:
            return False

    def _fixed_prompt(self) -> str:
        return build_system_prompt(workspace=self.workspace, tool_names=[], persona=self._persona(), dry_run=self.dry_run,
                                   skills_text=self._skills_text(), fixed=True)

    def _fix_the_top(self) -> None:
        """Make the top of the prompt the same for every request: the rules, the skill list and the meta tools. This
        request's own tools go in front of its words. The model server then has the top ready from the last request, or
        from `prime()` while the user was still talking (measured: 4 to 6 s less before the first word)."""
        ess = self._essential()
        mine = [t for t in self._offered if t not in ess]
        if not mine or not ess or not self._takes_late_tools():
            return
        self._with_request = for_this_request([t.schema() for t in mine], self._defaults().prompt_line(self._user_text))
        self._late = [t.name for t in mine]
        self._room = len(self._late) + MAX_LATE
        self._request_text = self._with_request + self._request_text
        self.messages[0] = {"role": "system", "content": self._fixed_prompt()}
        self.messages[1]["content"] = self._request_text

    async def prime(self) -> bool:
        """Let the model read the fixed top before there is a request. False if this model can't use that."""
        self.model = await self.manager.ensure("tool")
        ess = self._essential()
        if not ess or not self._takes_late_tools():
            return False
        from ..cli import chat_body
        body = chat_body(self.cfg, self.model, [{"role": "system", "content": self._fixed_prompt()},
                                                {"role": "user", "content": "Hi"}], False, max_tokens=1,
                         tools=[t.schema() for t in ess] + [self._final_tool()], tool_choice="none")
        async with self.manager.use(self.model):
            await self.backend.chat(self.model, body)
        return True

    def _final_tool(self) -> dict:
        t = self._all_tools().get("final_answer")
        return t.schema() if t is not None else FINAL_ANSWER_SCHEMA

    def _settle_late(self) -> None:
        """The conversation was shortened, so it is read again anyway, and the text that showed late tools may be gone:
        put them in the normal list."""
        if getattr(self, "_late", None):
            self._late = []
            self._request_text = self._request_text.replace(self._with_request, "", 1)
            self.messages[1]["content"] = self._request_text
            try:
                self.messages[0] = {"role": "system", "content": self._system_prompt()}
            except Exception:
                pass

    def _schemas(self) -> list[dict]:
        return [t.schema() for t in self._offered] + [self._final_schema]

    def _persona(self) -> str:
        return ((getattr(self.cfg, "data", {}) or {}).get("persona") or {}).get("name", "Timmy")

    def _skills_text(self) -> str:
        if self.skills is not None:
            try:
                return self.skills.catalog_text()
            except Exception as e:
                self._emit("error", where="skills_catalog", error=repr(e))
        return ""

    def _system_prompt(self) -> str:
        persona, skills_text = self._persona(), self._skills_text()
        ess = self._essential()
        limit = SYSTEM_PROMPT_LIMIT + self._skills_allowance(skills_text, ess)
        while True:
            names = [t.name for t in self._offered] + ["final_answer"]
            prompt = build_system_prompt(workspace=self.workspace, tool_names=names, persona=persona,
                                         dry_run=self.dry_run, skills_text=skills_text,
                                         defaults_text=self._defaults().prompt_line(self._user_text))
            core = [t for t in self._offered if t not in ess]
            if system_tokens(prompt, self._schemas()) < limit or len(core) <= 3:
                return prompt
            drop = core[-1]                       # lowest priority goes first; the meta tools stay
            self._offered = [t for t in self._offered if t is not drop]

    def _skills_allowance(self, skills_text: str, ess: list[Any]) -> int:
        """Extra system-turn tokens for the skill catalog and the two meta tools, so turning skills on doesn't
        squeeze core tools out (measured: inside a flat 1,500 a web request lost web_search and a UI request
        lost ui_act). Capped by ``skills.prompt_allowance`` (default 500; 0 = the strict Phase 2 limit)."""
        if self.skills is None:
            return 0
        sc = ((getattr(self.cfg, "data", {}) or {}).get("skills") or {})
        try:
            cap = int(sc.get("prompt_allowance", 500))
        except (TypeError, ValueError):
            cap = 500
        need = (estimate_tokens(skills_text) if skills_text else 0) + sum(
            estimate_tokens(json.dumps(t.schema(), ensure_ascii=False)) for t in ess)
        return max(0, min(cap, need))

    def _ctx_tokens(self) -> int:
        try:
            role = self.cfg.role("tool")
        except Exception:
            role = {}
        ctx = role.get("ctx")
        try:
            ctx = min(int(ctx or 10**9), int(self.cfg.model(self.model).get("ctx", ctx or 8192)))
        except Exception:
            ctx = int(ctx or 8192)
        return ctx

    # ---------- context capping ----------
    def _size(self) -> int:
        n = sum(len(json.dumps(s)) for s in self._schemas())
        for m in self.messages:
            n += len(m.get("content") or "") + 16
            for tc in m.get("tool_calls") or []:
                n += len(tc["function"].get("arguments") or "") + 32
        return int(n / CHARS_PER_TOKEN * getattr(self, "_dense", 1.0))

    def _fit(self) -> None:
        """Fold the oldest tool results into a rolling summary until we're under ctx-2048 tokens."""
        cap = self._ctx_tokens() - 2048
        if self._size() <= cap:
            return
        last_asst = max((i for i, m in enumerate(self.messages) if m["role"] == "assistant"), default=len(self.messages))
        for i, m in enumerate(self.messages[:last_asst]):
            if self._size() <= cap:
                break
            if m["role"] == "tool" and not m["content"].startswith("[folded"):
                name = self._call_names.get(m.get("tool_call_id"), "tool")
                gist = " ".join(m["content"].split())[:120]
                self._summary.append(f"- {name}: {gist}")
                m["content"] = "[folded into the summary of earlier results]"
            elif m["role"] == "assistant":
                for tc in m.get("tool_calls") or []:
                    a = tc["function"].get("arguments") or ""
                    if len(a) > 400:
                        try:
                            args = json.loads(a)
                            tc["function"]["arguments"] = json.dumps(
                                {k: (v[:120] + "…" if isinstance(v, str) and len(v) > 120 else v) for k, v in args.items()})
                        except Exception:
                            pass
        self._settle_late()
        if self._summary:
            self._summary = self._summary[-25:]   # rolling: keep the newest lines
            self.messages[1]["content"] = (self._request_text + "\n\n[Earlier results, summarised]\n"
                                           + "\n".join(self._summary))
        # Still too big (one huge recent result): squeeze the biggest tool message.
        while self._size() > cap:
            tools = [m for m in self.messages if m["role"] == "tool" and len(m["content"]) > 400]
            if not tools:
                break
            big = max(tools, key=lambda m: len(m["content"]))
            big["content"] = truncate(big["content"], len(big["content"]) // 2)

    # ---------- model calls ----------
    def _answer_token(self, text: str) -> None:
        if self._undone:             # _honest may rewrite it, so it isn't shown while it's being written
            return
        self._shown += text
        self._emit("answer_token", text=text)

    def _answer_reset(self, why: str) -> None:
        if self._shown:
            self._shown = ""
            self._emit("answer_reset", why=why)

    async def _stream(self, body: dict) -> dict:
        """One turn, streamed: the same message `backend.chat` would have returned."""
        from ..models.llamacpp import StreamBroken
        turn = TurnStream(self._answer_token, self._answer_reset)
        opts = {"stream_options": {"include_usage": True}}    # keeps the token metering
        try:
            async with aclosing(self.backend.chat_stream(self.model, {**body, **opts})) as chunks:
                async for chunk in chunks:
                    turn.feed(chunk)
            return turn.message()
        except StreamBroken:         # e.g. the server couldn't parse its own tool call: chat() tries those twice too
            self._answer_reset("the model's reply broke off")
            return _message(await self.backend.chat(self.model, body))

    async def _chat(self, thinking: bool, answer: bool = False, **extra: Any) -> dict:
        """One model turn. Our count of tokens is a guess, and lists of odd file names are bigger than they look. If the
        server says it's too much, use its count, shorten, and ask again."""
        for _ in range(2):
            try:
                return await self._chat_once(thinking, answer, **extra)
            except _TooLong as e:
                self._dense *= max(1.1, e.tokens / max(1, self._size()))
                self._answer_reset("shortening the conversation")
                self._fit()
                if "tools" in extra:             # shortening may have moved tools back to the top
                    extra["tools"] = self._schemas()
        try:
            return await self._chat_once(thinking, answer, **extra)
        except _TooLong as e:
            self._emit("error", where="model", error=repr(e))
            raise _Stop("error", "this was too much to keep in mind at once") from None

    async def _chat_once(self, thinking: bool, answer: bool = False, **extra: Any) -> dict:
        """`answer`: this turn may write the user's answer, so stream it if the backend can."""
        from ..cli import chat_body  # lazy: cli imports this module
        full = chat_body(self.cfg, self.model, self.messages, thinking, **extra)
        if self._late:
            full["chat_template_kwargs"] = {**(full.get("chat_template_kwargs") or {}), "late_tools": list(self._late)}
        self._has_read = True
        remaining = self._remaining()
        if remaining <= 0:
            raise _Stop("time_budget", f"ran past {self.time_budget_s:.0f} s")
        try:
            async with self.manager.use(self.model):
                if answer and self.on_event and getattr(self.backend, "streams", hasattr(self.backend, "chat_stream")):
                    return await asyncio.wait_for(self._stream(full), timeout=remaining)
                r = await asyncio.wait_for(self.backend.chat(self.model, full), timeout=remaining)
        except asyncio.TimeoutError:
            raise _Stop("time_budget", f"model call ran past {self.time_budget_s:.0f} s") from None
        except _Stop:
            raise
        except Exception as e:
            if "exceed_context_size" in str(e):
                m = re.search(r"n_prompt_tokens\D{1,6}(\d+)", str(e))
                self._audit("error", summary="the conversation didn't fit the model, shortening it")
                raise _TooLong(int(m.group(1)) if m else 0) from None
            self._audit("error", summary=f"model call failed: {e!r}"[:500])
            self._emit("error", where="model", error=repr(e))
            raise _Stop("error", f"model call failed: {e}") from None
        return _message(r)

    async def _plan(self) -> str | None:
        self.messages[1]["content"] = self._request_text + "\n\n" + PLAN_PROMPT
        # The same tools as every other turn, though it may not use them yet: without them the prompt starts differently
        # and the model reads all of it again, twice (measured: 7 s).
        msg = await self._chat(False, max_tokens=400, tools=self._schemas(), tool_choice="none")
        plan = _THINK.sub("", msg.get("content") or "").strip()
        self.messages[1]["content"] = self._request_text
        if not plan or "<tool_call>" in plan:
            return None
        self._request_text = self._request_text + "\n\n" + PLAN_PROMPT
        self.messages[1]["content"] = self._request_text
        self.messages.append({"role": "assistant", "content": plan})
        self.messages.append({"role": "user", "content": ACT_PROMPT})
        self._audit("plan", summary=plan)
        self._emit("plan", text=plan)
        return plan

    # ---------- the run ----------
    def _reset(self, request: str) -> None:
        self._t0 = self.clock()
        self.steps = 0
        self.denials = 0
        self._undone: list[tuple[str, str]] = []   # (what, why) of steps that were refused, for the last answer
        self._did = 0                             # steps that worked, not counting skills and tool lookups
        self._listed: tuple[list[str], int] | None = None   # (names, how many) if a folder listing is all that ran
        self.malformed = 0
        self.nudges = 0
        self.after_untrusted = False
        self.untrusted_source: str | None = None
        self.steered = False
        self._blocked_paths: tuple = ()
        self._refused_pages: tuple = ()
        self._user_text = request
        self._typed: dict[str, tuple] = {}     # field -> what was typed or tried there
        self._last_sig: str | None = None
        self._repeat = 0
        self._copy_told = False
        self._worked: set[str] = set()   # tools that did something in this run
        self._summary: list[str] = []
        self._dense = 1.0            # how much bigger the text really is than our guess
        self._call_names: dict[str, str] = {}
        self._request_text = with_time(request)
        self._think_next = False
        self._had_error = False
        self._shown = ""             # the answer text streamed since the last reset
        self.plan: str | None = None
        self._late: list[str] = []   # tools shown at the end of a tool result instead of at the top
        self._late_text = ""
        self._room = MAX_LATE
        self._with_request = ""      # this request's own tools, when the top of the prompt is the fixed one
        self._has_read = False       # has the model read this run's prompt yet?

    async def run(self, request: str) -> FinalAnswer:
        self._reset(request)
        self._audit("request", summary=request, workspace=str(self.workspace), dry_run=self.dry_run)
        try:
            return await self._run(request)
        except _Stop as s:
            return self._stopped(s.why, s.detail, await self._last_words(s.why))
        except asyncio.CancelledError:
            self._answer_reset("stopped")
            raise
        except Exception as e:  # last resort: never leave without a final record
            self._emit("error", where="loop", error=repr(e))
            try:
                self._audit("error", summary=f"loop crashed: {e!r}"[:500])
            except Exception:
                pass
            if type(e).__name__ == "BudgetError":      # not a bug: tell the user plainly what to do
                return self._stopped("error", str(e))
            return self._stopped("error", f"internal error: {e}")
        finally:
            await self._close_browser()
            await self._close_skills()

    async def _close_browser(self) -> None:
        """The browser session lives for one run: close it (and drop it, so the next run starts fresh)."""
        if self._ctx is None:
            return
        ex = getattr(self._ctx, "extras", None)
        if not isinstance(ex, dict) or ex.get("browser") is None:
            return
        browser = ex.pop("browser")
        try:
            await maybe_await(browser.close())
        except Exception as e:  # a stuck browser must not hide the answer
            self._emit("error", where="browser_close", error=repr(e))

    async def _run(self, request: str) -> FinalAnswer:
        if getattr(self, "_skills_error", None):
            self._emit("error", where="skills", error=f"skills are off for this run: {self._skills_error}")
        self._tool_context()   # ctx.extras["models"] is set before any tool runs
        self.model = await self.manager.ensure("tool")
        self._final_schema = FINAL_ANSWER_SCHEMA
        self._offered = self._select_tools(request)
        system = self._system_prompt()
        self.messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": self._request_text}]

        await self._preopen(request)
        self._fix_the_top()

        if self.force_plan if self.force_plan is not None else is_multi_step(request):
            self.plan = await self._plan()

        max_turns = self.step_budget + 6   # turns without tool calls (nudges, retries) are bounded too
        for _turn in range(max_turns):
            self._check_budgets()
            if self._had_error and self.plan:
                self.messages.append({"role": "user", "content": REPLAN_NOTE})
            think = self.thinking or (self._think_next and self.think_on_error)
            self._had_error = self._think_next = False
            self._fit()
            msg = await self._chat(think, answer=True, tools=self._schemas(),
                                   max_tokens=4096 if think else self.max_tokens)
            reasoning = (msg.get("reasoning_content") or "").strip()
            content = _THINK.sub("", msg.get("content") or "").strip()
            if reasoning:
                self._emit("thinking", text=reasoning[:2000])
            calls = msg.get("tool_calls") or []

            if not calls:
                if "<tool_call>" in content or "<function=" in content:   # a call the server couldn't parse
                    self._answer_reset("the tool call could not be read")
                    self.messages.append({"role": "assistant", "content": content})
                    self._malformed(None, "tool call text could not be parsed")
                    self.messages.append({"role": "user", "content":
                                          "Your tool call was not in a format I could read. Make the call again properly."})
                    continue
                if content:
                    return self._final_from_text(content)
                self.nudges += 1
                if self.nudges > 1:
                    raise _Stop("error", "the model returned nothing twice")
                self.messages.append({"role": "user", "content": NUDGE_NOTE})
                continue

            # Normalise and record the assistant turn exactly as sent back next time.
            norm = []
            for i, tc in enumerate(calls):
                fn = tc.get("function") or {}
                cid = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}_{i}"
                raw = fn.get("arguments")
                raw = raw if isinstance(raw, str) else json.dumps(raw or {})
                norm.append({"id": cid, "type": "function", "function": {"name": fn.get("name") or "", "arguments": raw}})
                self._call_names[cid] = fn.get("name") or ""
            self.messages.append({"role": "assistant", "content": content, "tool_calls": norm})
            if content:
                self._emit("thinking", text=content[:2000])

            final_args = None
            final_id = None
            others_ok = True
            stop: _Stop | None = None
            for tc in norm:
                cid, name, raw = tc["id"], tc["function"]["name"], tc["function"]["arguments"]
                if stop is not None:
                    self._audit_skip(cid, name, raw, "agent.stopped", f"not run: the run stopped ({stop.why})")
                    continue
                if name == "final_answer":
                    final_id = cid
                    try:
                        final_args = json.loads(raw or "{}")
                        if not isinstance(final_args, dict):
                            raise ValueError("not an object")
                    except Exception:
                        final_args = {"summary": content or raw}
                    continue
                try:
                    out, ok = await self._handle_call(cid, name, raw)
                except _Stop as s:
                    stop = s
                    out, ok = None, False
                others_ok = others_ok and ok
                if out is not None:
                    self.messages.append({"role": "tool", "tool_call_id": cid, "content": out + self._late_text})
                    self._late_text = ""
            if stop is not None:
                if final_id:
                    self._audit_skip(final_id, "final_answer", json.dumps(final_args), "agent.stopped", "run stopped")
                raise stop
            if final_id is not None:
                if len(norm) == 1 or others_ok:
                    return self._final(final_args)
                self._answer_reset("some calls in the same turn failed")
                self.messages.append({"role": "tool", "tool_call_id": final_id, "content":
                                      "Not finished: some calls in this turn failed. Look at their results first, "
                                      "then call final_answer on its own."})
        raise _Stop("step_budget", f"{max_turns} model turns without finishing")

    # ---------- one tool call ----------
    def _audit_skip(self, cid: str, name: str, raw: Any, rule: str, why: str) -> None:
        self._audit("decision", call_id=cid, tool=name, args=raw, decision="skip", rule=rule, summary=why)
        self._audit("result", call_id=cid, tool=name, ok=False, summary=why)

    def _malformed(self, cid: str | None, why: str, name: str = "", raw: Any = None) -> None:
        self.malformed += 1
        self._had_error = self._think_next = True
        self._audit("error", call_id=cid, tool=name, args=raw, summary=f"malformed tool call: {why}"[:500])
        self._emit("error", where="tool_call", tool=name, error=why)
        if self.malformed >= 2:
            raise _Stop("error", f"the model sent malformed tool calls twice ({why})")

    def _unnest(self, name: str, args: dict) -> dict:
        """The prompt says "Workspace: /Users/you/timmy-workspace", and now and then the model writes to
        "timmy-workspace/a.txt". That is relative, so the file landed in a second timmy-workspace inside the first.
        Taken off here, before the policy and the log, so all of them see the path that is really used."""
        ws = self.workspace.name
        if name not in _PATH_ARGS or not ws or os.path.lexists(self.workspace / ws) or \
                re.search(rf"\b(?:called|named)\s+\W?{re.escape(ws)}\b", self._user_text, re.I):
            return args                     # there really is such a folder, or you asked for one
        out = dict(args)
        for k in _PATH_ARGS[name]:
            v = args.get(k)
            if not isinstance(v, str) or ".." in v.split("/"):
                continue
            first, _, rest = v.removeprefix("./").partition("/")
            rest = rest.lstrip("/")
            if first.casefold() == ws.casefold() and (rest or name in _FOLDER_TOOLS):
                out[k] = rest or "."
        return out

    def _types_a_copy(self, args: dict) -> bool:
        """You asked for a copy, nothing has been copied yet, and the model starts typing a new file. Once it typed
        "[Content of thesis.md]" and called that the backup (D-73). It's told once per request."""
        if self._copy_told or "fs_copy" in self._worked or not _COPIES.search(self._user_text):
            return False
        if not any(t.name == "fs_copy" for t in self._offered):
            return False
        try:
            return not (Path(self.workspace) / Path(str(args.get("path") or "")).expanduser()).exists()
        except (OSError, ValueError, RuntimeError):
            return False

    async def _handle_call(self, cid: str, name: str, raw: str) -> tuple[str | None, bool]:
        """Returns (message for the model, ok). Raises _Stop to end the run."""
        # 1) Arguments must be a JSON object.
        try:
            args = json.loads(raw or "{}")
            if not isinstance(args, dict):
                raise ValueError(f"expected a JSON object, got {type(args).__name__}")
        except Exception as e:
            self._audit_skip(cid, name, raw, "agent.bad_args", f"arguments were not valid JSON: {e}")
            self._malformed(cid, f"bad arguments for {name}: {e}", name, raw)
            return (f"ERROR: the arguments for {name} were not a valid JSON object ({e}). "
                    "Send the call again with arguments that match the schema.", False)

        # "_" arguments are harness context the tool adds (page url, element name, field kind).
        # The model must not be able to set them, e.g. to make a "Buy now" click look like "Search".
        dropped = sorted(k for k in args if isinstance(k, str) and k.startswith("_"))
        if dropped:
            args = {k: v for k, v in args.items() if not (isinstance(k, str) and k.startswith("_"))}
            self._emit("error", where="tool_call", tool=name, error=f"ignored harness-only arguments {dropped}")

        try:
            self._check_budgets()
        except _Stop as s:
            self._audit_skip(cid, name, args, f"agent.{s.why}", f"not run: {s.detail}")
            raise
        self.steps += 1
        args = self._unnest(name, args)
        tool = self._all_tools().get(name)
        if tool is None and self.skills is not None:
            tool = await self._open_owner(name)
        plain = ""
        if tool is not None:
            try:
                plain = tool.plain(args)
            except Exception:
                plain = f"{name}({json.dumps(args)[:120]})"
        self._emit("tool_call", id=cid, tool=name, args=args, plain=plain)

        if tool is None:
            self._audit_skip(cid, name, args, "agent.unknown_tool", f"no tool called {name!r}")
            self._had_error = self._think_next = True
            known = ", ".join(t.name for t in self._offered)
            owner = None
            try:
                owner = self.skills.owner_of(name) if self.skills is not None else None
            except Exception:
                pass
            hint = f" It belongs to the {owner!r} skill: call activate_skill with name={owner!r} first." if owner else ""
            return f"ERROR: there is no tool called {name!r}.{hint} Available: {known}, final_answer.", False

        # 2) Loop detection: identical call back to back.
        sig = name + json.dumps(args, sort_keys=True)
        self._repeat = self._repeat + 1 if sig == self._last_sig else 1
        self._last_sig = sig
        if self._repeat >= 3:
            self._audit_skip(cid, name, args, "agent.loop", "same call a third time in a row")
            raise _Stop("loop", f"{name} was called with the same arguments three times in a row")
        if self._repeat == 2:
            self._audit_skip(cid, name, args, "agent.repeat", "same call twice in a row; not run again")
            self._emit("tool_result", id=cid, tool=name, ok=False, output=LOOP_NOTE)
            return LOOP_NOTE, False

        if name == "fs_write" and self._types_a_copy(args):
            self._copy_told = True
            self._last_sig = None        # sending it again on purpose is fine
            self._audit_skip(cid, name, args, "agent.typed_copy", "asked for a copy, but this types a new file")
            self._emit("tool_result", id=cid, tool=name, ok=False, output=COPY_NOTE)
            return COPY_NOTE, False

        # 3) Policy. tier_hint may add the tool's own "_" context (element name, field kind) to args.
        #    prepare() (e.g. a download's HEAD request) may touch the network, so it only runs after a
        #    first decision that isn't BLOCK; then the policy decides again and the stricter answer wins.
        ctx = self._tool_context()
        decision, hint = self._decide(tool, name, args, ctx)
        prep = getattr(tool, "prepare", None)
        if callable(prep) and _action(decision) != "block":
            try:
                extra = await maybe_await(prep(args, ctx))
                if isinstance(extra, dict):
                    args.update({k: v for k, v in extra.items() if isinstance(k, str) and k.startswith("_")})
            except Exception as e:  # without its context the policy still decides, just with less to go on
                self._emit("error", where="prepare", tool=name, error=repr(e))
            d2, hint2 = self._decide(tool, name, args, ctx)
            if _severity(d2) >= _severity(decision):
                decision, hint = d2, hint2
            try:
                plain = tool.plain(args)   # now it can name the file, size, target…
            except Exception:
                pass
        self._audit("proposal", call_id=cid, tool=name, args=args, tier=int(hint),
                    after_untrusted=self.after_untrusted, summary=plain)
        if name == "browser_type" and args.get("_target"):
            k = str(args["_target"])
            self._typed[k] = (self._typed.get(k, ()) + (str(args.get("text") or "")[:500],))[-5:]
        act = _action(decision)
        tier = int(getattr(decision, "tier", hint))
        self._audit("decision", call_id=cid, tool=name, args=args, tier=tier, decision=act,
                    rule=getattr(decision, "rule", ""), summary=getattr(decision, "reason", ""),
                    require_click=bool(getattr(decision, "require_click", False)))
        self._emit("decision", id=cid, tool=name, action=act, tier=tier, rule=getattr(decision, "rule", ""),
                   reason=getattr(decision, "reason", ""))

        if act == "block":
            why = getattr(decision, "reason", "blocked")
            self._audit("result", call_id=cid, tool=name, ok=False, summary=f"blocked: {why}")
            self._emit("tool_result", id=cid, tool=name, ok=False, output=f"blocked: {why}")
            self._had_error = self._think_next = True
            self._blocked_paths += blocked_targets(name, args, self.workspace)
            self._undone.append((plain or name, "blocked"))
            return (f"BLOCKED by Timmy's safety policy ({getattr(decision, 'rule', '')}): {why}. "
                    "Do not try this again or work around it. Pick a safer way, or call final_answer and explain."), False

        if act == "ask":
            req = ConfirmRequest(tool=name, args=args, decision=decision, plain=plain or name,
                                 source=self.untrusted_source if self.after_untrusted else None)
            try:
                yes = bool(await self.broker.ask(req, self.confirm_timeout_s))
            except Exception as e:
                yes = False
                self._emit("error", where="confirm", error=repr(e))
            self._audit("confirm", call_id=cid, tool=name, approved=yes, rule=getattr(decision, "rule", ""),
                        summary=plain)
            self._emit("confirm", id=cid, tool=name, approved=yes, plain=plain)
            if not yes:
                self.denials += 1
                self._undone.append((plain or name, "no"))
                if str(getattr(decision, "rule", "")).startswith("web.") and args.get("_url"):
                    self._refused_pages += (str(args["_url"]).split("#")[0],)
                self._audit("result", call_id=cid, tool=name, ok=False, summary="user said no")
                self._emit("tool_result", id=cid, tool=name, ok=False, output="the user said no")
                if self.denials >= 2:
                    raise _Stop("user_denied", "the user said no twice")
                return ("The user said no. Don't do this, and don't try to get the same effect another way. "
                        "Continue without it if you can, otherwise call final_answer."), False

        # 4) Run it.
        try:
            rt = getattr(tool, "run_timeout", None)
            limit = float(rt(args)) if callable(rt) else float(getattr(tool, "timeout_s", 30))
            timeout = min(limit + 15, max(self._remaining(), 1))   # the tool enforces its own limit; this is a backstop
            run_ctx = ctx
            if self.dry_run and (int(getattr(decision, "tier", 3)) == 0 or
                                 getattr(decision, "rule", None) in _DRY_RUN_REAL_RULES):
                # Tier 0 is read-only by the policy's own verdict: do the read for real, so a dry run
                # still sees real data (otherwise the model plans against "[dry run] would read…").
                import copy
                run_ctx = copy.copy(ctx)
                run_ctx.dry_run = False
            result = await asyncio.wait_for(tool.run(args, run_ctx), timeout=timeout)
            ok = bool(getattr(result, "ok", False))
            output = str(getattr(result, "output", ""))
            untrusted = bool(getattr(result, "untrusted", False))
            source = getattr(result, "source", None) or name
            undo = getattr(result, "undo", None)
            data = getattr(result, "data", None)
        except asyncio.TimeoutError:
            ok, output, untrusted, source, undo, data = False, f"{name} timed out", False, name, None, None
        except Exception as e:
            ok, output, untrusted, source, undo, data = (False, f"{name} failed: {type(e).__name__}: {e}", False,
                                                         name, None, None)
        if isinstance(data, dict) and data.get("suggest_tools"):
            self._late_text += self._offer_more(list(data["suggest_tools"]))
        self._audit("result", call_id=cid, tool=name, ok=ok, untrusted=untrusted, source=source if untrusted else None,
                    undo=undo, summary=output[:300], chars=len(output))
        self._emit("tool_result", id=cid, tool=name, ok=ok, output=output[:500], untrusted=untrusted)

        needs = data.get("needs_user") if isinstance(data, dict) else None
        note = None
        self._did += ok and name not in _META
        if ok:
            self._worked.add(name)
        if ok and name not in _META:
            names = data.get("names") if name == "fs_list" and isinstance(data, dict) else None
            self._listed = (list(names), int(data.get("count") or len(names))) if names and self._did == 1 else None
        if needs:   # login / CAPTCHA / bot wall: hand the page to the user (raises _Stop on cancel)
            note = await self._takeover(cid, name, args, needs, output)
            ok = True

        text = truncate(output, self.tool_output_cap)
        if untrusted:
            hits = looks_like_injection(output)
            if hits:
                self.after_untrusted = True
                self.untrusted_source = source
                self.steered = self.steered or talks_to_agent(hits)
                self._audit("injection_flag", call_id=cid, tool=name, source=source, summary="; ".join(hits)[:300])
                self._emit("injection_flag", id=cid, tool=name, source=source, matches=hits)
            elif self.strict_untrusted:
                self.after_untrusted = True
                self.untrusted_source = source
            text = wrap_untrusted(text, source)
        if not ok:
            self._had_error = self._think_next = True
            text = "ERROR: " + text
        if note:
            text = f"{text}\n{note}"
        return text, ok

    def _defaults(self) -> Any:
        from ..defaults import Defaults
        return Defaults.load(getattr(self.cfg, "home", None))

    async def _preopen(self, request: str) -> None:
        """Open an unmistakable skill drawer before the first model turn (agent/preopen.py says why). It goes
        through the normal activate_skill call path (policy, audit, events), recorded as if the model had
        called it, so the transcript looks the same; it just costs no model call."""
        if self.skills is None or "activate_skill" not in self._all_tools():
            return
        try:
            from .preopen import LEDGER_ASKS, pick, pick_apps, pick_asks
            cat = self.skills.catalog
            builtin = {n for n in cat.names() if getattr(cat.get(n), "builtin", False)}
            names = pick(request, builtin)
            drawers = {n: _app_title(cat.get(n)) for n in builtin if n.startswith("app-")}
            mine = self._defaults()
            if mine.calendar == "ledger" and LEDGER_ASKS.search(request) and "calendar" in builtin and "calendar" not in names:
                names.insert(0, "calendar")
            swaps = mine.swaps(request)          # "my notes" with Trilium as the notes app: its drawer, not Apple Notes'
            names = [n for n in names if n not in swaps]
            by_app = {title.casefold(): n for n, title in drawers.items()}
            own = [by_app[a.casefold()] for a in mine.apps_for(request) if a.casefold() in by_app]
            names += [d for d in dict.fromkeys(own + (pick_apps(request, drawers) or pick_asks(request, drawers))) if d not in names]
            if "claude" in names:                # its own tool beats clicking around in the app
                names = [n for n in names if n != "app-claude"]
        except Exception as e:
            self._emit("error", where="preopen", error=repr(e))
            return
        for name in names:
            cid = f"call_pre_{uuid.uuid4().hex[:8]}"
            raw = json.dumps({"name": name})
            self._call_names[cid] = "activate_skill"
            self.messages.append({"role": "assistant", "content": "",
                                  "tool_calls": [{"id": cid, "type": "function",
                                                  "function": {"name": "activate_skill", "arguments": raw}}]})
            try:
                out, _ok = await self._handle_call(cid, "activate_skill", raw)
            except Exception as e:   # never let a convenience break the run
                self.messages.pop()
                self._emit("error", where="preopen", skill=name, error=repr(e))
                continue
            self.messages.append({"role": "tool", "tool_call_id": cid, "content": out or ""})
            self._emit("skill_preopened", skill=name)

    async def _open_owner(self, name: str) -> Any:
        """The model called a tool of a built-in skill that isn't open (e.g. calc): open that skill (Tier 0,
        audited and shown as an event), then return the tool. User skills are never opened implicitly."""
        try:
            owner = self.skills.owner_of(name)
            skill = self.skills.catalog.get(owner) if owner else None
            if skill is None or not skill.builtin:
                return None
            res = await self.skills.activate(owner)
        except Exception as e:
            self._emit("error", where="skill_auto_open", tool=name, error=repr(e))
            return None
        if not getattr(res, "ok", False):
            return None
        self._audit("skill", tool=name, skill=owner, summary=f"opened the {owner} skill for {name}")
        self._emit("skill_auto_opened", tool=name, skill=owner)
        data = getattr(res, "data", None) or {}
        self._late_text += self._offer_more(list(data.get("suggest_tools") or []))
        return self._all_tools().get(name)

    def _decide(self, tool: Any, name: str, args: dict, ctx: Any) -> tuple[Any, Any]:
        try:
            hint = tool.tier_hint(args, ctx)
        except Exception as e:  # can't estimate -> conservative
            hint = Tier.WIDE
            self._emit("error", where="tier_hint", tool=name, error=repr(e))
        proposal = Proposal(tool=name, args=args, tier_hint=hint, after_untrusted=self.after_untrusted,
                            untrusted_source=self.untrusted_source if self.after_untrusted else None,
                            steered=self.steered, user_text=self._user_text,
                            field_had=self._typed.get(str(args.get("_target")), ()) if name == "browser_type" else (),
                            refused_pages=self._refused_pages, blocked_paths=self._blocked_paths)
        return self.policy.decide(proposal), hint

    # ---------- takeover (login, CAPTCHA, bot wall) ----------
    async def _takeover(self, cid: str, name: str, args: dict, needs: Any, output: str) -> str:
        """Hand the browser to the user. Returns the note for the model, or raises _Stop on cancel."""
        info = needs if isinstance(needs, dict) else {}
        kind = str(info.get("kind") or "check")
        url = str(info.get("url") or args.get("_url") or args.get("url") or "")
        host = str(info.get("host") or "")
        if not host and url:
            from urllib.parse import urlsplit
            try:
                host = urlsplit(url).hostname or ""
            except ValueError:
                host = ""
        reason = str(info.get("reason") or (needs if isinstance(needs, str) else "")
                     or f"{'a login' if kind == 'login' else 'a ' + kind.replace('_', ' ')}"
                        f"{' on ' + host if host else ''}")
        self._emit("needs_user", id=cid, tool=name, challenge=kind, reason=reason, url=url,
                   evidence=str(info.get("evidence") or "")[:300])
        self._audit("needs_user", call_id=cid, tool=name, rule=f"takeover.{kind}", summary=reason, url=url,
                    evidence=str(info.get("evidence") or "")[:300])
        browser = self._extras().get("browser")
        t_start = self.clock()
        handed = False
        try:
            if browser is not None:
                try:
                    await maybe_await(browser.start_takeover(reason))
                except Exception as e:
                    self._emit("error", where="start_takeover", error=repr(e))
            if self.takeover_broker is None:
                self._emit("error", where="takeover", error="no takeover broker: nobody to hand the page to")
            else:
                try:
                    handed = bool(await self.takeover_broker.handoff(reason, url))
                except Exception as e:
                    self._emit("error", where="takeover", error=repr(e))
        finally:
            if browser is not None:
                try:
                    await maybe_await(browser.end_takeover())
                except Exception as e:
                    self._emit("error", where="end_takeover", error=repr(e))
            self._t0 += max(0.0, self.clock() - t_start)   # the user's time isn't the agent's time
        self._audit("takeover", call_id=cid, tool=name, handed_back=handed, summary=reason)
        self._emit("takeover", id=cid, tool=name, handed_back=handed, reason=reason)
        if not handed:
            raise _Stop("user_takeover_cancelled", reason)
        self._last_sig = None    # the same call after a takeover is not a loop
        return ("The user took over the browser for this and handed it back. The page has probably changed: "
                "call browser_snapshot before doing anything else. Don't retry the check yourself.")

    # ---------- endings ----------
    def _final(self, args: dict) -> FinalAnswer:
        def _list(v):
            if v is None:
                return []
            return [str(x) for x in v] if isinstance(v, list) else [str(v)]
        needs = str(args.get("needs_user") or "").strip()
        if needs.lower().rstrip(".") in ("", "none", "null", "n/a", "no", "nothing"):
            needs = None
        verified, not_verified = _list(args.get("verified")), _list(args.get("not_verified"))
        if self.dry_run and verified:   # nothing ran, so nothing was verified
            not_verified = [f"(dry run) {v}" for v in verified] + not_verified
            verified = []
        fa = FinalAnswer(summary=str(args.get("summary") or "").strip() or "(no summary)",
                         verified=verified, not_verified=not_verified, needs_user=needs, steps=self.steps, stopped=None)
        return self._finish(fa)

    def _final_from_text(self, text: str) -> FinalAnswer:
        return self._finish(FinalAnswer(summary=text, verified=[], not_verified=["model skipped final_answer"],
                                        needs_user=None, steps=self.steps, stopped=None))

    async def _last_words(self, why: str) -> str:
        """Out of steps or going in circles: one more model turn, in which nothing runs, to tell the user what got
        done and what is in the way. Returns "" if that doesn't work out."""
        if why not in ("step_budget", "loop") or self.steps == 0 or self._remaining() < 20:
            return ""
        try:
            answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
            for m in list(self.messages):
                for tc in m.get("tool_calls") or []:
                    if tc["id"] not in answered:
                        self.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "Not run: no steps left."})
            self.messages.append({"role": "user", "content": LAST_WORDS_NOTE})
            self._fit()
            msg = await asyncio.wait_for(self._chat(False, tools=self._schemas(), max_tokens=300),
                                         timeout=min(60, self._remaining()))
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name") == "final_answer":
                    args = json.loads(fn.get("arguments") or "{}")
                    if str(args.get("summary") or "").strip():
                        return str(args["summary"]).strip()[:800]
            text = _THINK.sub("", msg.get("content") or "").strip()
            return "" if "<tool_call>" in text or "<function=" in text else text[:800]
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._emit("error", where="last_words", error=repr(e))
            return ""

    def _stopped(self, why: str, detail: str, words: str = "") -> FinalAnswer:
        if why in ("step_budget", "time_budget"):
            self._emit("budget", which=why, detail=detail, steps=self.steps)
        summaries = {
            "step_budget": "I ran out of steps before finishing.",
            "time_budget": "I ran out of time before finishing.",
            "loop": "I was going round in circles, so I stopped.",
            "user_denied": "You said no twice, so I stopped.",
            "user_takeover_cancelled": "The page needed you and the hand-over was cancelled, so I stopped.",
            "error": "Something went wrong, so I stopped.",
        }
        head = summaries.get(why, "Stopped.")
        fa = FinalAnswer(summary=f"{head} {words}" if words else f"{head} ({detail})" if detail else head,
                         verified=[], not_verified=[f"stopped early: {why}"],
                         needs_user=("Tell me whether to try again differently." if why == "user_denied" else
                                     (detail or "the page needs you") if why == "user_takeover_cancelled" else None),
                         steps=self.steps, stopped=why)
        return self._finish(fa)

    def _honest(self, fa: FinalAnswer) -> FinalAnswer:
        """After a refused step the model sometimes says it did it anyway (seen 2026-12-22: "Moved robot-test.txt … as
        requested", right after a no). So what didn't happen is written here, by code, and comes first. If nothing else
        worked either, the model's own story has nothing true to add, and goes. A blocked step only counts then: when
        other steps worked, it was often just a detour."""
        said_no = [what for what, why in self._undone if why == "no"]
        blocked = [what for what, why in self._undone if why == "blocked"]
        undone = said_no or ([] if self._did else blocked)
        if not undone or fa.stopped == "user_denied":
            return fa
        what = "; ".join(dict.fromkeys(w.strip().rstrip(".") for w in undone))
        fact = f"I didn't do this, because {'it needed a yes and got none' if said_no else 'my safety rules forbid it'}: {what}."
        fa.summary = f"{fact} {fa.summary}" if self._did or fa.stopped else fact
        fa.not_verified = [f"not done: {what}", *fa.verified, *fa.not_verified]
        fa.verified = []
        fa.refused = True
        return fa

    def _tell(self, fa: FinalAnswer) -> FinalAnswer:
        """"What's in the photos folder?" "Listed contents of the photos folder." (seen 2026-12-22). True, and no use.
        When a folder listing was the only step and the answer has no name and no number from it, the names are added."""
        if not self._listed or fa.stopped or self._undone or not _WHATS_IN.search(self._user_text):
            return fa
        names, count = self._listed
        said = fa.summary.lower()
        if re.search(r"\d", said) or any(Path(n).stem.lower() in said for n in names):
            return fa
        more = count - len(names[:_NAMES_TOLD])
        fa.summary = f"{fa.summary.rstrip()} In it: {', '.join(names[:_NAMES_TOLD])}" + (f", and {more} more." if more > 0 else ".")
        return fa

    def _finish(self, fa: FinalAnswer) -> FinalAnswer:
        fa = self._tell(self._honest(fa))
        if self._shown.strip() != fa.summary.strip():
            self._answer_reset(fa.stopped or "the final answer reads differently")
        try:
            self._audit("final", summary=fa.summary, verified=fa.verified, not_verified=fa.not_verified,
                        needs_user=fa.needs_user, steps=fa.steps, stopped=fa.stopped)
        except Exception:
            pass
        self._emit("final", summary=fa.summary, verified=fa.verified, not_verified=fa.not_verified,
                   needs_user=fa.needs_user, steps=fa.steps, stopped=fa.stopped)
        return fa


def _message(r: dict) -> dict:
    return (r.get("choices") or [{}])[0].get("message") or {}


async def maybe_await(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x
