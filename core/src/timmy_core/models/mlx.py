"""MLX backend (mlx_vlm.server): the alternative runtime, same interface as llama.cpp.

Differences that matter (DECISIONS D-02):
- One model per server process, so load() restarts the server with that model.
- No idle unload of its own, but our ModelManager owns idle timers anyway.
- Its default host is 0.0.0.0. We always pass --host 127.0.0.1.
- Only the Phase 1 benchmarks use it, so Timmy doesn't install it (D-72). For those: `uv run --with mlx-vlm==0.8.5 …`.
Model names: catalog entries with `mlx_dir` (relative to models_root/mlx).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from typing import Any, AsyncIterator

import httpx

from ..config import Config
from .backend import sse_lines
from .llamacpp import BackendError, _free_port
from .memory import tree_footprint

MLX_MODELS = {"qwen3.5-4b": "qwen3.5-4b-4bit"}   # catalog name -> folder under models_root/mlx


# It has nothing to save, but on SIGTERM it finishes the batch it is on first (2.4 s measured in the middle of a task).
STOP_GRACE_S = 0.3


class MLXBackend:
    name = "mlx"

    def __init__(self, cfg: Config, kv_bits: int = 8):
        self.cfg = cfg
        self.kv_bits = kv_bits
        self.proc: subprocess.Popen | None = None
        self.model: str | None = None
        self.port: int | None = None
        self._client: httpx.AsyncClient | None = None

    def _path(self, model: str) -> str:
        return str(self.cfg.models_root / "mlx" / MLX_MODELS[model])

    async def start(self) -> None:  # started lazily by load()
        return None

    async def load(self, model: str) -> None:
        if self.model == model and self.proc and self.proc.poll() is None:
            return
        await self.stop()
        self.port = _free_port(18802)
        log = open(self.cfg.home / "logs" / "mlx-server.log", "ab")
        args = [sys.executable, "-m", "mlx_vlm.server", "--host", "127.0.0.1", "--port", str(self.port),
                "--model", self._path(model), "--kv-bits", str(self.kv_bits)]
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self._client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}", timeout=600)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise BackendError("mlx server exited during load")
            try:
                j = (await self._client.get("/health")).json()
                if j.get("model_ready") is True:
                    self.model = model
                    return
            except (httpx.TransportError, ValueError):
                pass
            await asyncio.sleep(0.5)
        raise BackendError("mlx model did not become ready")

    async def unload(self, model: str) -> None:
        if self.model == model:
            await self.stop()

    async def loaded(self) -> set[str]:
        return {self.model} if self.model and self.proc and self.proc.poll() is None else set()

    def model_footprint(self, model: str) -> int:
        return tree_footprint(self.proc.pid) if self.model == model and self.proc else 0

    async def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc, self.model = None, None
        if self._client:
            await self._client.aclose()
            self._client = None

    def _body(self, model: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        b = {**body, "model": self._path(model), "stream": stream}
        kw = b.get("chat_template_kwargs") or {}
        if "enable_thinking" in kw:          # mlx_vlm reads a top-level flag too
            b["enable_thinking"] = kw["enable_thinking"]
        return b

    async def chat(self, model: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self._client.post("/v1/chat/completions", json=self._body(model, body, False))
        if r.status_code >= 400:
            raise BackendError(f"mlx chat: HTTP {r.status_code} {r.text[:300]}")
        return r.json()

    async def chat_stream(self, model: str, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream("POST", "/v1/chat/completions", json=self._body(model, body, True)) as r:
            if r.status_code >= 400:
                raise BackendError(f"mlx stream: HTTP {r.status_code} {(await r.aread())[:300]!r}")
            async for line in sse_lines(r):
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    yield json.loads(line[6:])
