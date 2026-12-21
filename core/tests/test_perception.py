"""perception.vision.look and the look tool, with a fake model backend (no model runs)."""
from __future__ import annotations

import contextlib
import struct
import sys
import zlib
from pathlib import Path

import pytest

from test_tools_common import FakeBridge, make_ctx
from timmy_core.perception import vision
from timmy_core.perception.vision import look, parse_point_detailed, point_prompt
from timmy_core.tools.perception import Look, remember_shot

REPO = Path(__file__).resolve().parents[2]
SETTINGS_PNG = REPO / "eval" / "vision" / "screens" / "settings.png"   # 1280 x 800


def write_png(path: Path, w: int, h: int) -> Path:
    """A black 8-bit greyscale PNG of w x h."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x00" * w for _ in range(h))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    path.write_bytes(png)
    return path


class FakeBackend:
    def __init__(self, reply: str = ""):
        self.reply = reply
        self.calls: list[tuple[str, dict]] = []

    async def chat(self, model: str, body: dict) -> dict:
        self.calls.append((model, body))
        return {"choices": [{"message": {"role": "assistant", "content": self.reply}}]}


class FakeManager:
    def __init__(self, model: str = "lfm3-vl-2b"):
        self.model = model
        self.ensured: list[str] = []
        self.busy = 0
        self.max_busy = 0

    async def ensure(self, role: str) -> str:
        self.ensured.append(role)
        return self.model

    @contextlib.asynccontextmanager
    async def use(self, model: str):
        assert model == self.model
        self.busy += 1
        self.max_busy = max(self.max_busy, self.busy)
        try:
            yield model
        finally:
            self.busy -= 1


def _text(body: dict) -> str:
    return body["messages"][0]["content"][1]["text"]


def _image_url(body: dict) -> str:
    return body["messages"][0]["content"][0]["image_url"]["url"]


# ---------------------------------------------------------------- same prompt/params/parser as the bench

def _bench():
    sys.path.insert(0, str(REPO / "eval" / "vision"))
    try:
        import bench_vision
    finally:
        sys.path.pop(0)
    return bench_vision


def test_point_prompt_and_params_match_the_bench():
    bv = _bench()
    instr = "Click the toggle next to Wi-Fi"
    assert point_prompt(instr) == bv.MODELS["lfm3-vl-2b"]["prompt"](instr)
    # run_live.py: request_params(model) + temperature 0 + seed 42
    expected = {**bv.request_params("lfm3-vl-2b"), "temperature": 0.0, "seed": 42}
    assert vision.POINT_PARAMS == expected
    msgs = bv.build_messages("lfm3-vl-2b", SETTINGS_PNG, instr)
    ours = vision.build_messages(SETTINGS_PNG, point_prompt(instr))
    assert ours == msgs


@pytest.mark.parametrize("reply", [
    '[{"point_2d": [842, 183], "label": "Wi-Fi toggle"}]',
    '```json\n[{"point_2d": [12, 990]}]\n```',
    "<think>hmm</think> click(x=500, y=250)",
    '{"bbox_2d": [100, 100, 300, 200]}',
    "the point is (0.42, 0.55)",
    '[{"point_2d": [1100, 700]}]',
    "I can't see it",
    "<think>still thinking",
])
def test_parser_matches_the_bench(reply):
    bv = _bench()
    assert vision.parse_point(reply, 1280, 800) == bv.parse_point("lfm3-vl-2b", reply, 1280, 800)


# ---------------------------------------------------------------- look()

async def test_point_mode_returns_pixels_and_screen_points(tmp_path):
    be = FakeBackend('[{"point_2d": [500, 250], "label": "Wi-Fi toggle"}]')
    mgr = FakeManager()
    out = await look(None, mgr, be, SETTINGS_PNG, "Click the toggle next to Wi-Fi", "point",
                     scale=2.0, origin=[100, 50])
    assert mgr.ensured == ["vision"] and mgr.max_busy == 1 and mgr.busy == 0
    model, body = be.calls[0]
    assert model == "lfm3-vl-2b"
    assert _text(body) == point_prompt("Click the toggle next to Wi-Fi")
    assert body["temperature"] == 0.0 and body["seed"] == 42 and body["max_tokens"] == 512
    assert _image_url(body).startswith("data:image/png;base64,")
    assert out["pixel"] == [640.0, 200.0]
    assert out["point"] == [100 + 320.0, 50 + 100.0]
    assert out["answer"] == "Wi-Fi toggle"
    assert (out["image_w"], out["image_h"], out["sent_w"], out["sent_h"]) == (1280, 800, 1280, 800)
    assert out["mode"] == "point" and out["latency_s"] >= 0


async def test_point_without_geometry_gives_pixels_only():
    out = await look(None, FakeManager(), FakeBackend('[{"point_2d": [500, 500]}]'), SETTINGS_PNG, "x", "point")
    assert out["pixel"] == [640.0, 400.0] and out["point"] is None


async def test_point_unparseable():
    out = await look(None, FakeManager(), FakeBackend("Sorry, no idea."), SETTINGS_PNG, "Click it", "point")
    assert out["pixel"] is None and out["point"] is None and out["raw"] == "Sorry, no idea."


async def test_answer_mode():
    be = FakeBackend("<think>looking</think>  The selected network is HomeNet. ")
    out = await look(None, FakeManager(), be, SETTINGS_PNG, "What is the selected network?")
    _, body = be.calls[0]
    assert body["max_tokens"] == 200 and body["temperature"] == 0.0
    assert _text(body).startswith("What is the selected network?")
    assert out["answer"] == "The selected network is HomeNet." and out["point"] is None


async def test_big_image_is_downscaled_and_mapped_back(tmp_path):
    big = write_png(tmp_path / "big.png", 2560, 1600)
    be = FakeBackend('[{"point_2d": [500, 500]}]')
    out = await look(None, FakeManager(), be, big, "Click the middle", "point", scale=2.0, origin=[0, 0])
    assert (out["sent_w"], out["sent_h"]) == (1280, 800)
    assert out["pixel"] == [1280.0, 800.0] and out["point"] == [640.0, 400.0]
    # a reply in pixels of the sent image is scaled back to the original too
    be.reply = '[{"point_2d": [1100, 700]}]'
    out = await look(None, FakeManager(), be, big, "Click", "point")
    assert out["coord_scale"] == "pixels" and out["pixel"] == [2200.0, 1400.0]
    assert big.exists()


async def test_look_rejects_bad_input(tmp_path):
    with pytest.raises(ValueError):
        await look(None, FakeManager(), FakeBackend(), SETTINGS_PNG, "q", "describe")
    with pytest.raises(vision.VisionError):
        await look(None, FakeManager(), FakeBackend(), tmp_path / "nope.png", "q")


# ---------------------------------------------------------------- the tool

def _ctx(tmp_path, bridge=None, models=True, reply='[{"point_2d": [500, 250], "label": "toggle"}]', **kw):
    ctx = make_ctx(tmp_path, bridge=bridge, **kw)
    be, mgr = FakeBackend(reply), FakeManager()
    ctx.extras = {"models": (mgr, be)} if models else {}
    return ctx, be, mgr


def _shot_bridge(tmp_path) -> tuple[FakeBridge, Path]:
    shot = write_png(tmp_path / "shot.png", 2940, 1912)
    return FakeBridge({"screenshot": {"path": str(shot), "w": 2940, "h": 1912, "scale": 2.0,
                                      "origin": [0, 0], "target": "screen"}}), shot


def test_tool_shape():
    t = Look()
    assert t.name == "look" and t.category == "ui"
    assert t.parameters["required"] == ["question"]
    assert t.tier_hint({"question": "q"}, None) == 0


async def test_tool_without_models_fails_cleanly(tmp_path):
    ctx, _, _ = _ctx(tmp_path, bridge=FakeBridge(), models=False)
    res = await Look().run({"question": "what is on screen?"}, ctx)
    assert not res.ok and res.data["error"] == "no_models"
    ctx2 = make_ctx(tmp_path)          # no extras attribute at all
    res = await Look().run({"question": "q"}, ctx2)
    assert not res.ok and res.data["error"] == "no_models"


async def test_tool_without_bridge(tmp_path):
    ctx, _, _ = _ctx(tmp_path)
    res = await Look().run({"question": "q"}, ctx)
    assert not res.ok and res.data["error"] == "no_bridge"


async def test_tool_screenshot_point_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.delenv("TIMMY_DEBUG", raising=False)
    bridge, shot = _shot_bridge(tmp_path)
    ctx, be, mgr = _ctx(tmp_path, bridge=bridge)
    res = await Look().run({"question": "Click the toggle", "mode": "point"}, ctx)
    assert res.ok, res.output
    assert bridge.calls == [("screenshot", {"target": "screen"})]
    assert res.untrusted and res.source == "look:screen"
    assert res.data["pixel"] == [1470.0, 478.0] and res.data["point"] == [735.0, 239.0]
    assert "x=735" in res.output and "y=239" in res.output
    assert not shot.exists(), "the screenshot must be deleted outside debug"
    assert res.data["path"] is None
    assert mgr.ensured == ["vision"]


async def test_tool_keeps_screenshot_in_debug(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMMY_DEBUG", "1")
    bridge, shot = _shot_bridge(tmp_path)
    ctx, _, _ = _ctx(tmp_path, bridge=bridge, reply="A settings window.")
    res = await Look().run({"question": "What is this?"}, ctx)
    assert res.ok and res.output == "A settings window."
    assert shot.exists() and res.data["path"] == str(shot)


async def test_tool_deletes_screenshot_even_when_model_fails(tmp_path, monkeypatch):
    monkeypatch.delenv("TIMMY_DEBUG", raising=False)
    bridge, shot = _shot_bridge(tmp_path)
    ctx, be, _ = _ctx(tmp_path, bridge=bridge)

    async def boom(model, body):
        raise RuntimeError("router died")
    be.chat = boom
    res = await Look().run({"question": "q"}, ctx)
    assert not res.ok and res.data["error"] == "model" and "router died" in res.output
    assert not shot.exists()


async def test_tool_with_path_skips_screenshot(tmp_path):
    bridge = FakeBridge()
    ctx, _, _ = _ctx(tmp_path, bridge=bridge)
    img = write_png(ctx.workspace / "pic.png", 1280, 800)
    res = await Look().run({"question": "Click it", "path": str(img), "mode": "point"}, ctx)
    assert res.ok and bridge.calls == []
    assert res.data["pixel"] == [640.0, 200.0] and res.data["point"] is None
    assert "don't click" in res.output
    assert img.exists(), "a given image is never deleted"
    remember_shot(img, 2.0, [10, 20])
    res = await Look().run({"question": "Click it", "path": str(img), "mode": "point"}, ctx)
    assert res.data["point"] == [10 + 320.0, 20 + 100.0]


async def test_tool_point_parse_failure(tmp_path):
    ctx, _, _ = _ctx(tmp_path, bridge=FakeBridge(), reply="nope")
    res = await Look().run({"question": "Click it", "path": str(SETTINGS_PNG), "mode": "point"}, ctx)
    assert not res.ok and res.data["error"] == "no_point"


async def test_tool_refuses_blocked_and_missing_paths(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    img = write_png(secret / "x.png", 10, 10)
    ctx, be, _ = _ctx(tmp_path, bridge=FakeBridge(), blocklist=[str(secret)])
    t = Look()
    assert t.tier_hint({"question": "q", "path": str(img)}, ctx) == 3
    res = await t.run({"question": "q", "path": str(img)}, ctx)
    assert not res.ok and res.data["error"] == "blocked" and be.calls == []
    res = await t.run({"question": "q", "path": str(tmp_path / "missing.png")}, ctx)
    assert not res.ok and res.data["error"] == "not_found"


async def test_tool_dry_run_does_nothing(tmp_path):
    bridge, shot = _shot_bridge(tmp_path)
    ctx, be, _ = _ctx(tmp_path, bridge=bridge, dry_run=True)
    res = await Look().run({"question": "q"}, ctx)
    assert res.ok and res.data["dry_run"] and bridge.calls == [] and be.calls == []
