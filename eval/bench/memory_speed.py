"""Phase 1 benchmark: how much memory each model really needs, and how fast it is.

For each configuration we start ONE server directly (not the router), so nothing
else is mixed in, then:
  * memory: llama.cpp's own breakdown (GPU + host + vision projector), read from its
    log at -lv 4. We also record the drop in macOS "available" memory as a cross-check.
    For MLX we use the server process's phys_footprint (MLX copies weights into
    Metal buffers, so footprint counts them).
  * speed: time-to-first-token (TTFT) and decode tokens/s, measured client-side with
    streaming. Prompt caching is turned off so every run pays the full prefill.
    Short prompt x3 and long prompt x2; we report the medians.
  * load time: process start -> /health OK.
  * thermal state before and after, because the M4 Air throttles when hot.

Usage (from timmy/core):
    uv run python ../eval/bench/memory_speed.py            # all configs
    uv run python ../eval/bench/memory_speed.py qwen3.5-4b  # configs whose name starts with this
    uv run --with mlx-vlm==0.8.5 python ../eval/bench/memory_speed.py qwen3.5-4b-mlx   # MLX is not installed otherwise
Results: docs/measurements/<date>-memory-speed.{json,md}; also updates
~/.timmy/state/model_sizes.json, which the ModelManager uses for its RAM budget.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))
from timmy_core.config import REPO_ROOT, load_config  # noqa: E402
from timmy_core.models.memory import footprint, low_power_or_hot  # noqa: E402

CFG = load_config()
ROOT = CFG.models_root
OUT = REPO_ROOT / "docs" / "measurements"
SCRATCH = CFG.home / "logs" / "bench"
SCRATCH.mkdir(parents=True, exist_ok=True)
PORT = 18890

# (config name, catalog model, ctx, runtime)
CONFIGS = [
    ("qwen3.5-4b+vision@4k", "qwen3.5-4b", 4096, "llama"),
    ("qwen3.5-4b+vision@12k", "qwen3.5-4b", 12288, "llama"),
    ("qwen3.5-4b+vision@32k", "qwen3.5-4b", 32768, "llama"),
    ("qwen3.5-4b-text@12k", "qwen3.5-4b-text", 12288, "llama"),
    ("lfm3-1.7b@12k", "lfm3-1.7b", 12288, "llama"),
    ("qwen3.5-0.8b@4k", "qwen3.5-0.8b", 4096, "llama"),
    ("lfm3-omni-2b-text@4k", "lfm3-omni-2b-text", 4096, "llama"),
    ("lfm3-omni-2b+vision@4k", "lfm3-omni-2b", 4096, "llama"),
    ("lfm3-vl-2b@4k", "lfm3-vl-2b", 4096, "llama"),
    ("holo2-4b@4k", "holo2-4b", 4096, "llama"),
    ("qwen3.5-4b-mlx@12k", "mlx:qwen3.5-4b-4bit", 12288, "mlx"),
]

SHORT = "Write a long, detailed story about a snail who wants to become a racing driver."
PARA = ("Timmy is a small local assistant that lives in the menu bar of a MacBook. It can open apps, "
        "read files, browse the web in its own browser and answer questions. ")


def long_prompt(target_tokens: int) -> str:
    # ~32 tokens per paragraph for these tokenizers; we check the real count in timings.
    n = max(1, target_tokens // 32)
    return "Read these notes and then write a story inspired by them.\n\n" + "\n".join(f"{i}. {PARA}" for i in range(n))


def parse_breakdown(log: str) -> dict:
    """Last memory breakdown printed by llama.cpp + vision projector sizes."""
    gpu = re.findall(r"MTL0 \(Apple M4\)\s*\|\s*(\d+)\s*=\s*(\d+)\s*\+\s*\(\s*(\d+)\s*=\s*(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)\s*\)\s*\+\s*(-?\d+)", log)
    host = re.findall(r"- Host\s*\|\s*(\d+)\s*=\s*(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)", log)
    out = {}
    if gpu:
        total, free, self_, model, ctx, comp, unacc = map(int, gpu[-1])
        out.update(gpu_used_mib=total - free, gpu_model_mib=model, gpu_context_mib=ctx,
                   gpu_compute_mib=comp, gpu_other_mib=unacc)
    if host:
        self_, model, ctx, comp = map(int, host[-1])
        out.update(host_mib=self_)
    mm = re.findall(r"load_hparams: model size:\s*([\d.]+) MiB", log)
    if mm:
        out["mmproj_weights_mib"] = float(mm[-1])
    kv = re.findall(r"KV buffer size =\s*([\d.]+) MiB", log)
    rs = re.findall(r"RS buffer size =\s*([\d.]+) MiB", log)
    out["kv_mib"] = float(kv[-1]) if kv else 0.0
    out["recurrent_state_mib"] = float(rs[-1]) if rs else 0.0
    if "gpu_used_mib" in out:
        out["total_mib"] = out["gpu_used_mib"] + out.get("host_mib", 0)
    return out


async def wait_health(client: httpx.AsyncClient, proc: subprocess.Popen, timeout=240) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if proc.poll() is not None:
            raise RuntimeError("server exited")
        try:
            r = await client.get("/health")
            j = r.json() if r.status_code == 200 else {}
            # llama-server: {"status": "ok"}; mlx_vlm.server: {"status": "healthy", "model_ready": true}
            if j.get("status") == "ok" or j.get("model_ready") is True:
                return time.monotonic() - t0
        except (httpx.TransportError, ValueError):
            pass
        await asyncio.sleep(0.2)
    raise RuntimeError("server not healthy")


async def one_run(client, model_id: str, prompt: str, max_tokens: int, extra: dict) -> dict:
    body = {"model": model_id, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "max_tokens": max_tokens, "temperature": 0.7, **extra}
    t0 = time.monotonic()
    first = None
    n_chunks = 0
    timings = {}
    async with client.stream("POST", "/v1/chat/completions", json=body) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            d = json.loads(line[6:])
            if d.get("timings"):
                timings = d["timings"]
            for ch in d.get("choices", []):
                delta = ch.get("delta", {})
                if delta.get("content") or delta.get("reasoning_content"):
                    if first is None:
                        first = time.monotonic()
                    n_chunks += 1
    end = time.monotonic()
    out = {"ttft_s": round((first or end) - t0, 3), "wall_s": round(end - t0, 3), "chunks": n_chunks}
    if timings:
        out.update(prompt_tokens=timings.get("prompt_n"), prompt_tps=round(timings.get("prompt_per_second", 0), 1),
                   gen_tokens=timings.get("predicted_n"), gen_tps=round(timings.get("predicted_per_second", 0), 1))
    elif first and n_chunks > 1:
        out.update(gen_tokens=n_chunks, gen_tps=round((n_chunks - 1) / (end - first), 1))
    return out


def start_llama(model: str, ctx: int, log_path: Path) -> subprocess.Popen:
    m = CFG.model(model)
    d = CFG.catalog["llama_defaults"]
    args = ["llama-server", "-m", str(ROOT / m["file"]), "-c", str(ctx), "--host", "127.0.0.1", "--port", str(PORT),
            "-ctk", d["cache-type-k"], "-ctv", d["cache-type-v"], "-fa", d["flash-attn"], "-np", "1",
            "--cache-ram", str(d["cache-ram"]), "-lv", "4", "--alias", model]
    args += ["--mmproj", str(ROOT / m["mmproj"])] if m.get("mmproj") else ["--no-mmproj"]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=open(log_path, "w"), stderr=subprocess.STDOUT)


def start_mlx(model_dir: str, log_path: Path) -> subprocess.Popen:
    args = [sys.executable, "-m", "mlx_vlm.server", "--host", "127.0.0.1", "--port", str(PORT),
            "--model", str(ROOT / "mlx" / model_dir), "--kv-bits", "8"]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=open(log_path, "w"), stderr=subprocess.STDOUT)


async def bench_config(name: str, model: str, ctx: int, runtime: str) -> dict:
    log_path = SCRATCH / f"{name.replace('/', '_')}.log"
    therm0 = low_power_or_hot()
    avail0 = psutil.virtual_memory().available
    proc = start_llama(model, ctx, log_path) if runtime == "llama" else start_mlx(model.split(":", 1)[1], log_path)
    res: dict = {"config": name, "model": model, "ctx": ctx, "runtime": runtime, "thermal_before": therm0}
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{PORT}", timeout=600) as client:
            res["load_s"] = round(await wait_health(client, proc), 2)
            model_id = model if runtime == "llama" else str(ROOT / "mlx" / model.split(":", 1)[1])
            think = CFG.model(model).get("thinking", {}) if runtime == "llama" else {"supported": True, "kwarg": "enable_thinking"}
            extra = {"cache_prompt": False, "ignore_eos": True} if runtime == "llama" else {}
            if think.get("supported"):
                extra["chat_template_kwargs"] = {think["kwarg"]: False}
                if runtime == "mlx":
                    extra["enable_thinking"] = False
            await one_run(client, model_id, "Hi", 8, extra)  # warm-up (shader/graph setup)
            shorts = [await one_run(client, model_id, SHORT, 128, extra) for _ in range(3)]
            long_tokens = min(3000, ctx - 400)
            longs = [await one_run(client, model_id, long_prompt(long_tokens), 64, extra) for _ in range(2)]
            res["avail_drop_gb"] = round((avail0 - psutil.virtual_memory().available) / 1e9, 2)
            fp = footprint(proc.pid)
            res["process_footprint_gb"] = round(fp.current / 1e9, 2) if fp else None
            res["process_peak_footprint_gb"] = round(fp.peak / 1e9, 2) if fp else None

            def med(rows, k):
                vals = [r[k] for r in rows if r.get(k) is not None]
                return round(statistics.median(vals), 3) if vals else None

            res["short"] = {"ttft_s": med(shorts, "ttft_s"), "gen_tps": med(shorts, "gen_tps"),
                            "gen_tokens": med(shorts, "gen_tokens"), "runs": shorts}
            res["long"] = {"prompt_tokens": med(longs, "prompt_tokens"), "ttft_s": med(longs, "ttft_s"),
                           "prompt_tps": med(longs, "prompt_tps"), "gen_tps": med(longs, "gen_tps"), "runs": longs}
    except Exception as e:
        res["error"] = repr(e)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    if runtime == "llama":
        res["memory"] = parse_breakdown(log_path.read_text(errors="replace"))
    res["thermal_after"] = low_power_or_hot()
    await asyncio.sleep(3)  # let memory settle before the next config
    return res


def write_report(results: list[dict], stamp: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{stamp}-memory-speed.json").write_text(json.dumps(results, indent=2))
    lines = [f"# Memory & speed — {stamp}", "",
             "Measured on this Mac (M4 Air, 24 GB, macOS 26.7.3) by `eval/bench/memory_speed.py`. Thinking off.",
             "**Real RAM** = llama.cpp's own allocations (GPU + host, incl. vision projector). "
             "*avail drop* = how much macOS 'available' memory fell (noisy: macOS also compresses other apps).", "",
             "| config | real RAM | weights | KV + state | load | TTFT short | gen tok/s | prefill tok/s (≈3k prompt) | TTFT long | avail drop |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        if r.get("error"):
            lines.append(f"| {r['config']} | ERROR {r['error'][:60]} |||||||||")
            continue
        mem = r.get("memory", {})
        real = f"{mem['total_mib'] / 1024:.2f} GB" if mem.get("total_mib") else f"{r.get('process_footprint_gb')} GB (footprint)"
        w = f"{mem.get('gpu_model_mib', 0) / 1024:.2f} GB" if mem else "—"
        kv = f"{(mem.get('kv_mib', 0) + mem.get('recurrent_state_mib', 0)):.0f} MiB" if mem else "—"
        lines.append(f"| {r['config']} | {real} | {w} | {kv} | {r['load_s']} s | {r['short']['ttft_s']} s | "
                     f"{r['short']['gen_tps']} | {r['long']['prompt_tps']} | {r['long']['ttft_s']} s | {r['avail_drop_gb']} GB |")
    therm = [r["config"] for r in results if (r.get("thermal_after") or {}).get("thermal_throttled")]
    lines += ["", f"Thermal throttling seen after: {', '.join(therm) or 'none'}.",
              f"Low Power Mode: {any((r.get('thermal_before') or {}).get('low_power') for r in results)}."]
    md = OUT / f"{stamp}-memory-speed.md"
    md.write_text("\n".join(lines) + "\n")
    return md


async def main() -> None:
    only = sys.argv[1:] or [""]
    todo = [c for c in CONFIGS if any(c[0].startswith(o) for o in only)]
    stamp = dt.date.today().isoformat()
    results = []
    for name, model, ctx, rt in todo:
        print(f"→ {name}", flush=True)
        r = await bench_config(name, model, ctx, rt)
        print("  ", json.dumps({k: r.get(k) for k in ("load_s", "avail_drop_gb", "error")}),
              json.dumps(r.get("memory", {}).get("total_mib")), json.dumps(r.get("short", {}).get("gen_tps")), flush=True)
        results.append(r)
    # Merge with earlier runs of the same day, so re-running one config keeps the others.
    prev_path = OUT / f"{stamp}-memory-speed.json"
    if prev_path.exists():
        done = {r["config"] for r in results}
        order = [c[0] for c in CONFIGS]
        merged = [r for r in json.loads(prev_path.read_text()) if r["config"] not in done] + results
        results = sorted(merged, key=lambda r: order.index(r["config"]) if r["config"] in order else 99)
    md = write_report(results, stamp)
    # Feed the ModelManager real sizes (per catalog model at its default ctx).
    sizes_path = CFG.state_dir / "model_sizes.json"
    sizes = json.loads(sizes_path.read_text()) if sizes_path.exists() else {}
    for r in results:
        mem = r.get("memory", {})
        if mem.get("total_mib") and r["runtime"] == "llama" and r["ctx"] == CFG.model(r["model"]).get("ctx"):
            sizes[r["model"]] = int(mem["total_mib"] * 1024 * 1024)
    sizes_path.write_text(json.dumps(sizes, indent=2))
    print(f"\nreport: {md}\nsizes: {sizes_path}")


if __name__ == "__main__":
    asyncio.run(main())
