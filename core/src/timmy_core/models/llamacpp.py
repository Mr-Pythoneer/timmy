"""llama.cpp backend: one `llama-server` in router mode, started only when needed.

How router mode works (llama.cpp b12977 tools/server/README.md, "Using multiple
models"): the main process reads a presets INI and starts a separate child
`llama-server` per model when told to load it. We start it with
--no-models-autoload so nothing loads unless the ModelManager says so. That
matters because e.g. GET /metrics?model=X would otherwise autoload X (issue #35289).
We also don't use --sleep-idle-seconds: a sleeping worker can keep its memory
(issue #25570), so the manager unloads idle models itself.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import psutil

from ..config import Config
from ..recovery import drop_child, note_child, reap_orphans
from .backend import sse_lines
from .memory import tree_footprint
from .template import write_late_template


# It has nothing to save, but on SIGTERM it finishes the batch it is on first (2.4 s measured in the middle of a task).
STOP_GRACE_S = 0.3


class StreamBroken(RuntimeError):
    """A streamed reply failed after it had started (chat() reports the same failure as an HTTP 500)."""


class BackendError(RuntimeError):
    pass


def _free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # our last router's port may sit in TIME_WAIT
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise BackendError("no free port")


def write_presets(cfg: Config, path: Path, ctx_overrides: dict[str, int] | None = None,
                  late: set[str] | None = None) -> Path:
    """Generate the llama-server presets INI from config/models.yaml. Models that can take tools late go into `late`."""
    root = cfg.models_root
    lines = ["version = 1", "", "[*]"]
    for k, v in cfg.catalog["llama_defaults"].items():
        lines.append(f"{k} = {v}")
    for name, m in cfg.catalog["models"].items():
        model_file = root / m["file"]
        if not model_file.exists():
            continue  # not downloaded: simply not offered
        lines += ["", f"[{name}]", f"model = {model_file}"]
        ctx = (ctx_overrides or {}).get(name, m.get("ctx", 4096))
        lines.append(f"ctx-size = {ctx}")
        if m.get("mmproj"):
            lines.append(f"mmproj = {root / m['mmproj']}")
        else:
            lines.append("no-mmproj = true")
        if m.get("late_tools") and (tpl := write_late_template(name, model_file, path.parent / "templates")):
            lines.append(f"chat-template-file = {tpl}")
            if late is not None:
                late.add(name)
        think = m.get("thinking", {})
        if think.get("supported"):
            # Default off; requests can still turn it on per call.
            lines.append('chat-template-kwargs = {"%s": %s}' % (think["kwarg"], "true" if think.get("default") else "false"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


class LlamaRouterBackend:
    name = "llama.cpp"

    def __init__(self, cfg: Config, ctx_overrides: dict[str, int] | None = None, log_path: Path | None = None):
        self.cfg = cfg
        self.ctx_overrides = ctx_overrides or {}
        self.proc: subprocess.Popen | None = None
        self.port: int | None = None
        self.log_path = log_path or (cfg.home / "logs" / "llama-server.log")
        self._client: httpx.AsyncClient | None = None
        self._workers: dict[str, int] = {}
        self._late: set[str] = set()

    # ---------- process lifecycle ----------
    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    async def start(self) -> None:
        if self.running:
            return
        await asyncio.to_thread(reap_orphans, self.cfg.run_dir)     # a killed core's model server still holds its RAM
        rt = self.cfg.data["runtime"]
        exe = shutil.which(rt["llama_server"]) or rt["llama_server"]
        self._late = set()
        ini = write_presets(self.cfg, self.cfg.run_dir / "models.ini", self.ctx_overrides, self._late)
        self.port = _free_port(int(rt["port"]))
        args = [exe, "--models-preset", str(ini), "--host", "127.0.0.1", "--port", str(self.port),
                "--models-max", str(rt["models_max"]), "--no-models-autoload", "--metrics"]
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        log.write(f"\n==== {time.ctime()} {' '.join(args)}\n".encode())
        log.flush()
        # New process group, so stop() can take the router AND its model workers down together.
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        note_child(self.cfg.run_dir, self.proc.pid, "llama-server", group=True)
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=httpx.Timeout(600, connect=5))
        (self.cfg.run_dir / "llama-router.json").write_text(json.dumps({"pid": self.proc.pid, "port": self.port}))
        t0 = time.monotonic()
        await self._wait_ready()
        self.last_start_s = time.monotonic() - t0
        with open(self.cfg.state_dir / "router_starts.jsonl", "a") as f:  # tracks the rare ~60 s stall
            f.write(json.dumps({"t": time.time(), "seconds": round(self.last_start_s, 2)}) + "\n")

    async def _wait_ready(self, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.running:
                raise BackendError(f"llama-server exited early, see {self.log_path}")
            try:
                r = await self._client.get("/models")
                if r.status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.2)
        raise BackendError("llama-server router did not become ready")

    async def stop(self) -> None:
        pid = self.proc.pid if self.proc else None
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=STOP_GRACE_S)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if pid is not None:
            drop_child(self.cfg.run_dir, pid)
        self.proc = None
        self._workers.clear()
        if self._client:
            await self._client.aclose()
            self._client = None

    # ---------- model control ----------
    async def models(self) -> list[dict[str, Any]]:
        r = await self._client.get("/models", params={"autoload": "false"})
        r.raise_for_status()
        return r.json()["data"]

    async def status(self, model: str) -> str:
        for m in await self.models():
            if m["id"] == model:
                st = m.get("status", {})
                return st.get("value", "unknown") if isinstance(st, dict) else str(st)
        raise BackendError(f"{model} is not offered by the router (not downloaded?)")

    async def loaded(self) -> set[str]:
        if not self.running:
            return set()
        out = set()
        for m in await self.models():
            st = m.get("status", {})
            if (st.get("value") if isinstance(st, dict) else st) in ("loaded", "loading", "sleeping"):
                out.add(m["id"])
        return out

    async def _wait_status(self, model: str, want: set[str], timeout: float) -> None:
        deadline = time.monotonic() + timeout
        last = "?"
        while time.monotonic() < deadline:
            last = await self.status(model)
            if last in want:
                return
            if last == "unloaded" and "loaded" in want:
                raise BackendError(f"{model} failed to load, see {self.log_path}")
            await asyncio.sleep(0.25)
        raise BackendError(f"{model} stuck in state {last!r}")

    async def load(self, model: str) -> None:
        await self.start()
        if await self.status(model) == "loaded":
            return
        before = self._children()
        r = await self._client.post("/models/load", json={"model": model})
        if r.status_code >= 400 and "already" not in r.text:
            raise BackendError(f"load {model}: HTTP {r.status_code} {r.text[:200]}")
        t0 = time.monotonic()
        await self._wait_status(model, {"loaded"}, timeout=180)
        self.last_load_s = time.monotonic() - t0
        new = self._children() - before
        if len(new) == 1:
            self._workers[model] = new.pop()

    async def unload(self, model: str) -> None:
        if not self.running:
            return
        r = await self._client.post("/models/unload", json={"model": model})
        if r.status_code >= 400 and "not" not in r.text:
            raise BackendError(f"unload {model}: HTTP {r.status_code} {r.text[:200]}")
        await self._wait_status(model, {"unloaded"}, timeout=30)
        self._workers.pop(model, None)

    def _children(self) -> set[int]:
        if not self.running:
            return set()
        try:
            return {c.pid for c in psutil.Process(self.proc.pid).children(recursive=False)}
        except psutil.Error:
            return set()

    def worker_pid(self, model: str) -> int | None:
        """PID of the child llama-server serving `model`.

        Recorded at load time as "the child that appeared". Matching on the command
        line would be ambiguous: two presets can share one .gguf (with and without
        the vision projector).
        """
        pid = self._workers.get(model)
        if pid and psutil.pid_exists(pid):
            return pid
        self._workers.pop(model, None)
        return None

    def model_footprint(self, model: str) -> int:
        pid = self.worker_pid(model)
        return tree_footprint(pid) if pid else 0

    def router_footprint(self) -> int:
        """Router process alone (excluding model workers)."""
        from .memory import footprint
        if not self.running:
            return 0
        fp = footprint(self.proc.pid)
        return fp.current if fp else 0

    # ---------- inference ----------
    def late_tools(self, model: str) -> bool:
        """Can this model get tools in the middle of a task (models/template.py)?"""
        return model in self._late

    async def chat(self, model: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = {**body, "model": model, "stream": False}
        for attempt in range(2):  # issue #35274: router proxy can 500 on large bodies
            r = await self._client.post("/v1/chat/completions", json=payload)
            if r.status_code == 500 and attempt == 0:
                await asyncio.sleep(0.5)
                continue
            if r.status_code >= 400:
                raise BackendError(f"chat {model}: HTTP {r.status_code} {r.text[:300]}")
            out = r.json()
            self._account(model, out.get("timings") or {})
            return out
        raise BackendError("unreachable")

    def _account(self, model: str, t: dict[str, Any]) -> None:
        """GPU work per model: prompt tokens actually computed vs reused from the KV cache, tokens generated
        and milliseconds spent. Read by `gpu_stats()` (efficiency measurements and the status call)."""
        st = self.__dict__.setdefault("_gpu", {}).setdefault(model, {"calls": 0, "prompt_computed": 0,
                                                                    "prompt_cached": 0, "generated": 0, "ms": 0.0})
        st["calls"] += 1
        st["prompt_computed"] += int(t.get("prompt_n") or 0)
        st["prompt_cached"] += int(t.get("cache_n") or 0)
        st["generated"] += int(t.get("predicted_n") or 0)
        st["ms"] += float(t.get("prompt_ms") or 0) + float(t.get("predicted_ms") or 0)

    def gpu_stats(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self.__dict__.get("_gpu", {}).items()}

    async def chat_stream(self, model: str, body: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        payload = {**body, "model": model, "stream": True}
        timings: dict[str, Any] = {}
        for attempt in range(2):  # the same retry as chat(): nothing has been streamed yet
            async with self._client.stream("POST", "/v1/chat/completions", json=payload) as r:
                if r.status_code == 500 and attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                if r.status_code >= 400:
                    raise BackendError(f"stream {model}: HTTP {r.status_code} {(await r.aread())[:300]!r}")
                async for line in sse_lines(r):
                    if not line.startswith("data: "):
                        continue
                    data = line[6:]
                    if data.strip() == "[DONE]":
                        self._account(model, timings)
                        return
                    chunk = json.loads(data)
                    if chunk.get("error"):
                        raise StreamBroken(f"stream {model}: {str(chunk['error'])[:300]}")
                    timings = chunk.get("timings") or timings
                    yield chunk
            raise StreamBroken(f"stream {model}: ended early")
