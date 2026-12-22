"""ModelManager: which model is loaded, when, and whether it fits.

Rules (PLAN.md §6, DECISIONS D-02):
- Lazy: a model loads the first time a role needs it.
- Budget: everything Timmy has loaded must stay under resources.ram_budget_gb,
  AND macOS must keep resources.safety_margin_gb free. Free memory is measured
  from the OS, so LM Studio/Ollama holding models is taken into account.
- LRU: if a new model doesn't fit, unload the least-recently-used idle model first.
- Idle: each role has idle_unload_min. Halved in Low Power Mode or when the Mac is
  thermally throttled.
- When nothing is loaded for a while, the llama-server router itself is stopped,
  so idle Timmy costs ~0.

Size estimates come from measurements: the Phase 1 benchmark (eval/bench/memory_speed.py)
reads llama.cpp's own memory breakdown (weights + KV + compute + vision projector) for
each model and writes it to ~/.timmy/state/model_sizes.json. Until a model has been
measured we estimate file size + 25 %.

Why not just ask macOS per process? Measured 2026-12-20: model weights are
memory-mapped, so phys_footprint and RSS both under-count them (Qwen3.5-4B showed
0.36-3.82 GB RSS for the same 4.6 GB of real allocations). llama.cpp's own
accounting is the reliable number.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..config import Config
from .backend import ModelBackend
from .memory import biggest_apps, gb, low_power_or_hot, pressure, system_available


SWAP_DISK_MIN = 10 * 10**9      # don't push the Mac into swap with less disk than this left


class BudgetError(RuntimeError):
    """Raised when a model can't be loaded without breaking the RAM budget."""


@dataclass
class Loaded:
    model: str
    roles: set[str] = field(default_factory=set)
    last_used: float = field(default_factory=time.monotonic)
    busy: int = 0


class ModelManager:
    def __init__(self, cfg: Config, backend: ModelBackend, *, available_fn=system_available,
                 throttle_fn=low_power_or_hot, clock=time.monotonic, pressure_fn=pressure,
                 biggest_fn=biggest_apps):
        self.cfg = cfg
        self.backend = backend
        self.loaded: dict[str, Loaded] = {}
        self._available = available_fn
        self._throttle = throttle_fn
        self._clock = clock
        self._pressure = pressure_fn
        self._biggest = biggest_fn
        self._lock = asyncio.Lock()
        self._sizes_path = cfg.state_dir / "model_sizes.json"
        self._sizes: dict[str, int] = json.loads(self._sizes_path.read_text()) if self._sizes_path.exists() else {}
        self._idle_task: asyncio.Task | None = None
        self._roles_of: dict[str, str] = {}
        self._empty_since: float | None = None
        self.events: list[dict[str, Any]] = []   # what happened and why (shown in the panel later)

    # ---------- sizes and budget ----------
    @property
    def budget(self) -> int:
        return int(float(self.cfg.data["resources"]["ram_budget_gb"]) * 1e9)

    @property
    def margin(self) -> int:
        return int(float(self.cfg.data["resources"]["safety_margin_gb"]) * 1e9)

    def estimate(self, model: str) -> int:
        if model in self._sizes:
            return self._sizes[model]
        m = self.cfg.model(model)
        files = [m["file"]] + ([m["mmproj"]] if m.get("mmproj") else [])
        size = sum((self.cfg.models_root / f).stat().st_size for f in files if (self.cfg.models_root / f).exists())
        return int(size * 1.25)

    def record_size(self, model: str, measured: int) -> None:
        if measured > 0:
            self._sizes[model] = measured
            self._sizes_path.write_text(json.dumps(self._sizes, indent=2))

    def used(self) -> int:
        return sum(self.estimate(m) for m in self.loaded)

    def _log(self, kind: str, **kw: Any) -> None:
        self.events.append({"t": time.time(), "event": kind, **kw})

    # ---------- public API ----------
    async def ensure(self, role: str) -> str:
        """Make sure the model for `role` is loaded; return its name."""
        return await self.ensure_model(self.cfg.model_for_role(role), role)

    async def ensure_model(self, model: str, role: str) -> str:
        """Load a specific catalog model to serve `role` (e.g. the session's escalation model)."""
        async with self._lock:
            if model in self.loaded:
                ent = self.loaded[model]
                ent.roles.add(role)
                ent.last_used = self._clock()
                return model
            await self._make_room(model)
            t0 = time.monotonic()
            await self.backend.load(model)
            took = time.monotonic() - t0
            self.loaded[model] = Loaded(model, {role}, self._clock())
            self._log("load", model=model, role=role, seconds=round(took, 2), estimate=self.estimate(model))
            self._empty_since = None
            self._roles_of[model] = role
            if self._idle_task is None or self._idle_task.done():      # nothing to watch before the first model
                self.start_idle_loop()
            return model

    async def warm(self, role: str) -> bool:
        """Load the model for `role` early (the user has started talking), but only into memory that is really free:
        nothing is unloaded or squeezed for a guess."""
        model = self.cfg.model_for_role(role)
        async with self._lock:
            if model in self.loaded:
                return True
            need = self.estimate(model)
            if self.used() + need > self.budget or self._available() - need < self.margin:
                self._log("warm-skipped", model=model)
                return False
        await self.ensure_model(model, role)
        return True

    async def _make_room(self, model: str) -> None:
        need = self.estimate(model)
        if need > self.budget:
            raise BudgetError(f"{model} needs ~{gb(need)}, more than the whole budget ({gb(self.budget)})")
        # 1) Timmy's own budget: unload LRU idle models until it fits.
        while self.used() + need > self.budget:
            victim = self._lru_idle()
            if not victim:
                raise BudgetError(f"{model} (~{gb(need)}) doesn't fit next to busy models "
                                  f"({gb(self.used())} of {gb(self.budget)} used)")
            await self._unload(victim, reason="budget")
        # 2) The whole Mac: keep the safety margin free (counts other apps too).
        while self._available() - need < self.margin:
            victim = self._lru_idle()
            if not victim:
                # memory from an unload a moment ago may not be back yet: give macOS a moment, once
                if await self._settle(need):
                    break
                if self._can_squeeze(model, need):
                    break
                raise BudgetError(self._no_room(model, need))
            freed = self.estimate(victim)
            before = self._available()
            await self._unload(victim, reason="memory pressure")
            await self._settle(need, expect_gain=freed, before=before)

    @property
    def squeeze(self) -> int:
        return int(float(self.cfg.data["resources"].get("squeeze_gb", 2.0)) * 1e9)

    def _can_squeeze(self, model: str, need: int) -> bool:
        """Load anyway and let macOS make the room (D-38). It compresses other apps' idle memory by itself as soon
        as something asks for more; "available" doesn't count that, so the plain check refuses too early. Allowed
        up to `resources.squeeze_gb` short, never at critical pressure, and only with disk left for swap."""
        short = self.margin - (self._available() - need)
        p = self._pressure()
        ok = short <= self.squeeze and p.get("level", 1) < 4 and p.get("disk_free", 0) >= SWAP_DISK_MIN
        self._log("squeeze" if ok else "squeeze-refused", model=model, short=gb(short), level=p.get("level"),
                  disk_free=gb(int(p.get("disk_free", 0))))
        return ok

    def _no_room(self, model: str, need: int) -> str:
        try:
            top = ", ".join(f"{n} ({gb(b)})" for n, b in self._biggest())
        except Exception:
            top = ""
        return (f"Your Mac is too low on memory for me to think: I need about {gb(need)} and only "
                f"{gb(self._available())} can be freed up. " + (f"Biggest apps right now: {top}. " if top else "")
                + "Quit one and ask me again.")

    async def _settle(self, need: int, *, expect_gain: int = 0, before: int | None = None,
                      timeout_s: float = 3.0) -> bool:
        """Wait (up to timeout_s) until the margin fits or the expected memory came back after an unload.
        Measured 2026-12-21: right after llama-server unloads a model, available memory hasn't risen yet, so
        the check failed by 0.08 GB with the room really there (docs/measurements/2026-12-21-voice-e2e.json)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s:
            avail = self._available()
            if avail - need >= self.margin:
                return True
            if before is not None and expect_gain and avail - before >= expect_gain * 0.6:
                return avail - need >= self.margin
            await asyncio.sleep(0.25)
        return self._available() - need >= self.margin

    def _lru_idle(self) -> str | None:
        idle = [e for e in self.loaded.values() if e.busy == 0]
        return min(idle, key=lambda e: e.last_used).model if idle else None

    async def _unload(self, model: str, reason: str) -> None:
        await self.backend.unload(model)
        self.loaded.pop(model, None)
        self._log("unload", model=model, reason=reason)
        if not self.loaded:
            self._empty_since = self._clock()

    def use(self, model: str) -> "_Use":
        """`async with mgr.use(model):` marks a model busy so it is never unloaded mid-request."""
        return _Use(self, model)

    def idle_limit(self, model: str) -> float:
        ent = self.loaded[model]
        mins = min(float(self.cfg.role(r).get("idle_unload_min", 5)) for r in ent.roles)
        t = self._throttle() if self.cfg.data["resources"].get("throttle_on_thermal", True) else {}
        if t.get("low_power") or t.get("thermal_throttled"):
            mins /= 2
        if self._available() < self.margin:      # squeezed: give the memory back to the user's apps sooner
            mins /= 2
        return mins * 60

    async def reap_idle(self, router_idle_s: float = 60) -> None:
        """One pass of the idle timer (the background loop calls this every 15 s)."""
        async with self._lock:
            now = self._clock()
            for model, ent in list(self.loaded.items()):
                if ent.busy == 0 and now - ent.last_used > self.idle_limit(model):
                    await self._unload(model, reason="idle")
            if not self.loaded and self._empty_since is not None and now - self._empty_since > router_idle_s:
                stop = getattr(self.backend, "stop", None)
                if stop:
                    await stop()
                    self._log("router-stop", reason="nothing loaded")
                self._empty_since = None

    def start_idle_loop(self, every_s: float = 15) -> None:
        async def loop():
            while True:
                await asyncio.sleep(every_s)
                try:
                    await self.reap_idle()
                except Exception as e:  # keep the timer alive; report instead
                    self._log("idle-error", error=repr(e))
        self._idle_task = asyncio.create_task(loop())

    async def shutdown(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        stop = getattr(self.backend, "stop", None)
        if stop:                    # ending the server frees every model at once; unloading them one by one is slower
            await stop()
        for m in list(self.loaded):
            if stop:
                self.loaded.pop(m, None)
                self._log("unload", model=m, reason="shutdown")
            else:
                await self._unload(m, reason="shutdown")

    def status(self) -> dict[str, Any]:
        out = {"budget": gb(self.budget), "used": gb(self.used()), "macos_available": gb(self._available()), "models": {}}
        now = self._clock()
        for m, e in self.loaded.items():
            out["models"][m] = {"roles": sorted(e.roles), "budgeted": gb(self.estimate(m)),
                                "process_footprint": gb(self.backend.model_footprint(m)),
                                "idle_s": round(now - e.last_used), "unload_after_s": round(self.idle_limit(m)),
                                "busy": e.busy}
        return out


class _Use:
    def __init__(self, mgr: ModelManager, model: str):
        self.mgr, self.model = mgr, model

    async def __aenter__(self):
        if self.model not in self.mgr.loaded:       # unloaded while a task waited for the user (a login, a question)
            await self.mgr.ensure_model(self.model, self.mgr._roles_of.get(self.model, "tool"))
        self.mgr.loaded[self.model].busy += 1
        return self.model

    async def __aexit__(self, *exc):
        ent = self.mgr.loaded.get(self.model)
        if ent:
            ent.busy -= 1
            ent.last_used = self.mgr._clock()
