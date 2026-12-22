"""ModelManager rules, tested with a fake backend (no real models, runs in < 1 s)."""
from __future__ import annotations

import asyncio
import pytest

from timmy_core.config import load_config
from timmy_core.models.llamacpp import write_presets
from timmy_core.models.manager import BudgetError, ModelManager

GB = 1_000_000_000


class FakeBackend:
    name = "fake"

    def __init__(self, sizes):
        self.sizes, self.live, self.calls, self.stopped = sizes, set(), [], False

    async def load(self, m):
        self.calls.append(("load", m)); self.live.add(m)

    async def unload(self, m):
        self.calls.append(("unload", m)); self.live.discard(m)

    async def stop(self):
        self.stopped = True

    def model_footprint(self, m):
        return self.sizes[m] if m in self.live else 0


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(tmp_path, sizes, budget_gb=8, available=20 * GB, throttle=None, roles=None, level=1, disk=100 * GB):
    cfg = load_config(user_path=tmp_path / "none.yaml", overrides={
        "paths": {"home": str(tmp_path)},
        "resources": {"ram_budget_gb": budget_gb, "safety_margin_gb": 1.5},
        "roles": roles or {
            "tool": {"model": "qwen3.5-4b", "idle_unload_min": 5},
            "vision": {"model": "same-as-tool", "idle_unload_min": 5},
            "chat": {"model": "qwen3.5-0.8b", "idle_unload_min": 15},
        },
    })
    be = FakeBackend(sizes)
    clock = Clock()
    mgr = ModelManager(cfg, be, available_fn=lambda: available,
                       throttle_fn=throttle or (lambda: {}), clock=clock,
                       pressure_fn=lambda: {"level": level, "disk_free": disk},
                       biggest_fn=lambda: [("Zen", 15 * GB), ("Roblox", 3 * GB)])
    mgr._sizes = dict(sizes)  # pretend these were measured before
    return mgr, be, clock


async def test_lazy_load_and_vision_shares_tool_model(tmp_path):
    mgr, be, _ = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB})
    assert be.calls == []                                  # nothing loads up front
    assert await mgr.ensure("tool") == "qwen3.5-4b"
    assert await mgr.ensure("vision") == "qwen3.5-4b"      # shared: no second load
    assert be.calls == [("load", "qwen3.5-4b")]


async def test_lru_unload_when_over_budget(tmp_path):
    mgr, be, clock = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB, "holo2-4b": 3.5 * GB},
                          roles={"tool": {"model": "qwen3.5-4b"}, "chat": {"model": "qwen3.5-0.8b"},
                                 "vision": {"model": "holo2-4b"}})
    await mgr.ensure("chat"); clock.t = 10
    await mgr.ensure("tool"); clock.t = 20               # 5 GB used
    await mgr.ensure("vision")                           # +3.5 GB > 8 GB: evict LRU = chat
    assert ("unload", "qwen3.5-0.8b") in be.calls
    assert set(mgr.loaded) == {"qwen3.5-4b", "holo2-4b"}


async def test_busy_model_is_never_evicted(tmp_path):
    mgr, be, _ = make(tmp_path, {"qwen3.5-4b": 5 * GB, "holo2-4b": 4 * GB},
                      roles={"tool": {"model": "qwen3.5-4b"}, "vision": {"model": "holo2-4b"}})
    await mgr.ensure("tool")
    async with mgr.use("qwen3.5-4b"):
        with pytest.raises(BudgetError):
            await mgr.ensure("vision")
    assert ("unload", "qwen3.5-4b") not in be.calls


async def test_respects_macos_free_memory(tmp_path):
    # Plenty of Timmy budget, but the Mac only has 3 GB free (e.g. LM Studio holds a model).
    mgr, _, _ = make(tmp_path, {"qwen3.5-4b": 4 * GB}, available=3 * GB)
    with pytest.raises(BudgetError, match=r"too low on memory.*Zen \(15.00 GB\)"):
        await mgr.ensure("tool")


@pytest.mark.parametrize("available,level,disk,loads", [
    (4.58, 2, 28, True),      # the user's Mac, 2026-12-21: 0.62 GB short of the margin at "warning" pressure
    (3.3, 1, 28, True),       # 1.9 GB short: inside squeeze_gb
    (3.1, 1, 28, False),      # 2.1 GB short: too much to ask of the compressor
    (4.58, 4, 28, False),     # critical pressure: macOS is already killing things
    (4.58, 2, 5, False),      # no disk left for swap
])
async def test_squeezes_other_apps_when_a_bit_short(tmp_path, available, level, disk, loads):
    """D-38: macOS compresses idle memory when asked for more, so a small shortfall loads anyway."""
    mgr, be, _ = make(tmp_path, {"qwen3.5-4b": 3.7 * GB}, available=available * GB, level=level, disk=disk * GB)
    if loads:
        await mgr.ensure("tool")
        assert be.calls == [("load", "qwen3.5-4b")] and mgr.events[0]["event"] == "squeeze"
    else:
        with pytest.raises(BudgetError):
            await mgr.ensure("tool")
        assert be.calls == []


async def test_gives_memory_back_sooner_when_squeezed(tmp_path):
    roomy, _, _ = make(tmp_path, {"qwen3.5-4b": 3.7 * GB})
    tight, _, _ = make(tmp_path, {"qwen3.5-4b": 3.7 * GB}, available=4.58 * GB)
    await roomy.ensure("tool"); await tight.ensure("tool")
    tight._available = lambda: 1 * GB
    assert tight.idle_limit("qwen3.5-4b") == roomy.idle_limit("qwen3.5-4b") / 2


async def test_refuses_model_bigger_than_budget(tmp_path):
    mgr, _, _ = make(tmp_path, {"qwen3.5-4b": 9 * GB})
    with pytest.raises(BudgetError, match="more than the whole budget"):
        await mgr.ensure("tool")


async def test_idle_unload_then_router_stops(tmp_path):
    mgr, be, clock = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB})
    await mgr.ensure("tool"); await mgr.ensure("chat")
    clock.t = 5 * 60 + 1                                  # tool idle > 5 min, chat < 15 min
    await mgr.reap_idle()
    assert set(mgr.loaded) == {"qwen3.5-0.8b"}
    clock.t = 15 * 60 + 2
    await mgr.reap_idle()
    assert mgr.loaded == {} and not be.stopped           # router waits a little longer
    clock.t += 61
    await mgr.reap_idle()
    assert be.stopped                                     # idle Timmy = no model server at all


async def test_low_power_halves_idle_timer(tmp_path):
    mgr, _, clock = make(tmp_path, {"qwen3.5-4b": 4 * GB}, throttle=lambda: {"low_power": True})
    await mgr.ensure("tool")
    assert mgr.idle_limit("qwen3.5-4b") == 150            # 5 min / 2


async def test_presets_ini_pins_context_and_thinking_off(tmp_path):
    cfg = load_config(user_path=tmp_path / "none.yaml")
    ini = write_presets(cfg, tmp_path / "models.ini").read_text()
    assert "cache-ram = 512" in ini and "cache-type-k = q8_0" in ini
    if (cfg.models_root / cfg.model("qwen3.5-4b")["file"]).exists():
        sect = ini.split("[qwen3.5-4b]")[1].split("\n[")[0]
        assert "ctx-size = 12288" in sect
        assert '"enable_thinking": false' in sect
        assert "mmproj = " in sect
        text = ini.split("[qwen3.5-4b-text]")[1].split("\n[")[0]
        assert "no-mmproj = true" in text


async def test_waits_for_memory_to_come_back_after_an_unload(tmp_path):
    """Measured 2026-12-21: right after the chat model was unloaded to make room for the tool model, macOS hadn't
    released its memory yet and the load failed by 0.08 GB. The manager now waits briefly for it."""
    mgr, be, _ = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB})
    await mgr.ensure("chat")
    state = {"reads": 0}

    def avail():
        state["reads"] += 1
        if "qwen3.5-0.8b" in mgr.loaded:
            return int(5.3 * GB)                 # chat loaded: 4 + 1.5 margin doesn't fit
        return int(5.3 * GB) if state["reads"] < 4 else int(6.5 * GB)   # memory returns a beat later
    mgr._available = avail
    assert await mgr.ensure("tool") == "qwen3.5-4b"
    assert "qwen3.5-0.8b" not in mgr.loaded and state["reads"] >= 4


async def test_the_idle_timer_really_runs(tmp_path):
    """It was never started: reap_idle was tested, but nothing called it (found by soak-live, 2026-12-22)."""
    mgr, be, clock = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB})
    assert mgr._idle_task is None
    await mgr.ensure("tool")
    assert mgr._idle_task is not None and not mgr._idle_task.done()
    task = mgr._idle_task
    await mgr.ensure("chat")
    assert mgr._idle_task is task
    await mgr.shutdown()
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()


async def test_a_model_unloaded_during_a_long_wait_comes_back(tmp_path):
    mgr, be, clock = make(tmp_path, {"qwen3.5-4b": 4 * GB, "qwen3.5-0.8b": 1 * GB})
    m = await mgr.ensure("chat")
    clock.t = 3600
    await mgr.reap_idle()
    assert m not in mgr.loaded
    async with mgr.use(m):
        assert mgr.loaded[m].busy == 1 and mgr.loaded[m].roles == {"chat"}
    await mgr.shutdown()
