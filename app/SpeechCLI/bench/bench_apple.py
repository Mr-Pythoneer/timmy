#!/usr/bin/env python3
"""Benchmark timmy-stt (Apple SpeechTranscriber) on the synthetic clips.

    python3 app/SpeechCLI/bench/bench_apple.py [--clips ~/timmy-sandbox/voice-clips]
        [--bin app/SpeechCLI/build/timmy-stt] [--out docs/measurements/2026-12-21-stt-apple.json]

Passes:
  file          `timmy-stt file <wav> --json` per clip (elapsed_s = analysis start -> final)
  stream        WAV frames piped to `timmy-stt stream` at real-time pace (100 ms chunks),
                like a live mic; finalize_s = stdin EOF -> final text (measured inside the
                tool) and finalize_wall_s = EOF -> final JSON line read by this process.
  stream_fast   same with --fast (fastResults reporting option).

Stdlib only. Never touches the microphone.
"""
import argparse
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import threading
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))

# ---------------------------------------------------------------- normalisation / WER
ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def n2w(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        rest = n % 100
        return ONES[n // 100] + " hundred" + ("" if rest == 0 else " " + n2w(rest))
    if n < 1_000_000:
        rest = n % 1000
        return n2w(n // 1000) + " thousand" + ("" if rest == 0 else " " + n2w(rest))
    return " ".join(ONES[int(d)] for d in str(n))


def _time(m):
    h, mi = int(m.group(1)), int(m.group(2))
    if mi == 0:
        return n2w(h) + " o'clock"
    return n2w(h) + " " + ("oh " + n2w(mi) if mi < 10 else n2w(mi))


def normalize(s: str) -> list:
    s = s.lower().replace("\u2019", "'")
    s = re.sub(r"\b((?:[a-z]\.){2,})", lambda m: m.group(1).replace(".", ""), s)  # p.m. i.b. -> pm ib
    s = re.sub(r"(\d+)\s*%", r"\1 percent", s)
    s = s.replace("\u00f7", " divided by ").replace("\u00d7", " times ")
    s = re.sub(r"\b(\d{1,2}):(\d{2})\b", _time, s)
    # Apple writes spoken clock times without a colon: "at 930", "starts at 715"
    s = re.sub(r"\b(at|until|by) (\d{1,2})([0-5]\d)\b",
               lambda m: m.group(1) + " " + _time(re.match(r"(\d+):(\d+)", f"{m.group(2)}:{m.group(3)}")), s)
    s = re.sub(r"([a-z0-9]{2,})\.([a-z]{2,})\b", r"\1 dot \2", s)                # github.com
    s = re.sub(r"\d+", lambda m: " " + n2w(int(m.group(0))) + " ", s)
    s = s.replace("-", " ").replace("'", "")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(\w+) o clock\b", r"\1 oclock", s)
    return s.split()


def edit_distance(a: list, b: list) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def wer(ref: str, hyp: str) -> float:
    r, h = normalize(ref), normalize(hyp)
    return edit_distance(r, h) / max(1, len(r))


# ---------------------------------------------------------------- runners
def run_file(binary, path):
    t = time.monotonic()
    p = subprocess.run([binary, "file", path, "--json"], capture_output=True, text=True, timeout=60)
    wall = time.monotonic() - t
    line = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else "{}"
    out = json.loads(line)
    out["process_wall_s"] = round(wall, 3)
    out["exit"] = p.returncode
    return out


def run_stream(binary, path, fast=False, chunk_ms=100):
    with wave.open(path) as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1, "need 16-bit mono"
        rate = w.getframerate()
        pcm = w.readframes(w.getnframes())
    args = [binary, "stream", "--rate", str(rate)] + (["--fast"] if fast else [])
    t_spawn = time.monotonic()
    p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ready = threading.Event()
    lines = []  # (monotonic, obj)
    err = []

    def read_err():
        for raw in p.stderr:
            err.append(raw.decode(errors="replace").rstrip())
            if b"ready in" in raw:
                ready.set()
        ready.set()

    def read_out():
        for raw in p.stdout:
            lines.append((time.monotonic(), json.loads(raw)))

    te = threading.Thread(target=read_err, daemon=True)
    to = threading.Thread(target=read_out, daemon=True)
    te.start()
    to.start()
    ready.wait(30)
    t_ready = time.monotonic()
    step = int(rate * chunk_ms / 1000) * 2
    t0 = time.monotonic()
    for k, off in enumerate(range(0, len(pcm), step)):
        target = t0 + k * chunk_ms / 1000.0
        d = target - time.monotonic()
        if d > 0:
            time.sleep(d)
        p.stdin.write(pcm[off:off + step])
        p.stdin.flush()
    # the last chunk "arrives" one chunk later in real time; end-of-speech is then
    end = t0 + ((len(pcm) + step - 1) // step) * chunk_ms / 1000.0
    d = end - time.monotonic()
    if d > 0:
        time.sleep(d)
    t_eof = time.monotonic()
    p.stdin.close()
    p.wait(60)
    to.join(5)
    te.join(5)
    final = next((o for _, o in reversed(lines) if "text" in o or "error" in o), {})
    t_final = next((t for t, o in reversed(lines) if "text" in o), None)
    partials = [(t, o["partial"]) for t, o in lines if "partial" in o]
    before_eof = [txt for t, txt in partials if t <= t_eof]
    return {
        "text": final.get("text"),
        "error": final.get("error"),
        "finalize_s": final.get("finalize_s"),
        "finalize_wall_s": round(t_final - t_eof, 3) if t_final else None,
        "startup_s": round(t_ready - t_spawn, 3),
        "first_partial_s": round(partials[0][0] - t0, 3) if partials else None,
        "n_partials": len(partials),
        "partial_at_eof": before_eof[-1] if before_eof else "",
        "audio_s": final.get("audio_s"),
        "exit": p.returncode,
    }


# ---------------------------------------------------------------- stats
def pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = max(0, min(len(xs) - 1, int(round(q / 100.0 * len(xs) + 0.5)) - 1))
    return xs[k]


def stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return {"mean": round(statistics.mean(xs), 3), "median": round(statistics.median(xs), 3),
            "p90": round(pct(xs, 90), 3), "max": round(max(xs), 3), "n": len(xs)}


def summarize(rows, passes):
    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.mean(xs), 4) if xs else None

    summary = {"n_clips": len(rows)}
    if "file" in passes:
        summary["file"] = {
            "elapsed_s": stats([r.get("elapsed_s") for r in rows]),
            "prepare_s": stats([r.get("prepare_s") for r in rows]),
            "process_wall_s": stats([r.get("file_process_wall_s") for r in rows]),
            "mean_wer": mean([r.get("wer") for r in rows]),
            "exact_after_normalise": sum(1 for r in rows if r.get("wer") == 0),
            "mean_wer_by_voice": {v: mean([r["wer"] for r in rows if r["voice"] == v])
                                  for v in sorted({r["voice"] for r in rows})},
        }
    for name in ("stream", "stream_fast"):
        if name in passes:
            ss = [r[name] for r in rows]
            summary[name] = {
                "finalize_s": stats([s["finalize_s"] for s in ss]),
                "finalize_wall_s": stats([s["finalize_wall_s"] for s in ss]),
                "startup_s": stats([s["startup_s"] for s in ss]),
                "first_partial_s": stats([s["first_partial_s"] for s in ss]),
                "mean_wer": mean([s["wer"] for s in ss]),
                "exact_after_normalise": sum(1 for s in ss if s["wer"] == 0),
                "errors": sum(1 for s in ss if s.get("error") or s.get("exit")),
            }
    summary["audio_s"] = stats([r.get("audio_s") for r in rows])

    return summary


def rescore(path):
    doc = json.load(open(path))
    rows = doc["clips"]
    passes = [p for p in ("file", "stream", "stream_fast") if p == "file" and "text" in rows[0] or p in rows[0]]
    for r in rows:
        if "text" in r:
            r["wer"] = round(wer(r["expected"], r.get("text") or ""), 3)
        for name in ("stream", "stream_fast"):
            if name in r:
                r[name]["wer"] = round(wer(r["expected"], r[name].get("text") or ""), 3)
    doc["summary"] = summarize(rows, passes)
    doc = {"summary": doc["summary"], **{k: v for k, v in doc.items() if k != "summary"}}
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    print(json.dumps(doc["summary"], indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", default=os.path.expanduser("~/timmy-sandbox/voice-clips"))
    ap.add_argument("--bin", default=os.path.join(REPO, "app/SpeechCLI/build/timmy-stt"))
    ap.add_argument("--out", default=os.path.join(REPO, "docs/measurements/2026-12-21-stt-apple.json"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--passes", default="file,stream,stream_fast")
    ap.add_argument("--rescore", action="store_true", help="recompute WER + summary of an existing --out file")
    a = ap.parse_args()
    if a.rescore:
        return rescore(a.out)

    clips = json.load(open(os.path.join(a.clips, "clips.json")))
    if a.limit:
        clips = clips[: a.limit]
    passes = a.passes.split(",")
    check = json.loads(subprocess.run([a.bin, "check"], capture_output=True, text=True).stdout)

    rows = []
    for i, c in enumerate(clips):
        path = os.path.join(a.clips, c["file"])
        row = {"file": c["file"], "voice": c.get("voice"), "expected": c["text"]}
        if "file" in passes:
            f = run_file(a.bin, path)
            row.update(text=f.get("text"), elapsed_s=f.get("elapsed_s"), prepare_s=f.get("prepare_s"),
                       file_process_wall_s=f.get("process_wall_s"), audio_s=f.get("audio_s"),
                       wer=round(wer(c["text"], f.get("text") or ""), 3))
        for name, fast in (("stream", False), ("stream_fast", True)):
            if name in passes:
                s = run_stream(a.bin, path, fast=fast)
                s["wer"] = round(wer(c["text"], s.get("text") or ""), 3)
                row[name] = s
                if name == "stream":
                    row["finalize_s"] = s["finalize_s"]
                    row.setdefault("audio_s", s["audio_s"])
        rows.append(row)
        print(f"[{i + 1}/{len(clips)}] {c['file']}: {row.get('text')!r} wer={row.get('wer')} "
              f"elapsed={row.get('elapsed_s')} finalize={row.get('finalize_s')} "
              f"fast_finalize={row.get('stream_fast', {}).get('finalize_s')}", flush=True)

    summary = summarize(rows, passes)

    doc = {
        "summary": summary,
        "what": "Apple SpeechAnalyzer + SpeechTranscriber (en-US, on-device) via app/SpeechCLI timmy-stt; "
                "synthetic `say` clips from eval/voice/make_clips.sh (16 kHz mono Int16).",
        "how": {
            "file": "timmy-stt file <wav> --json; elapsed_s = first buffer fed -> last final result; "
                    "prepare_s = prepareToAnalyze + start (model attach), separate process per clip",
            "stream": "16 kHz Int16 piped at real-time pace in 100 ms chunks; stdin closed one chunk after the "
                      "last one was written (= end of speech); finalize_s measured inside timmy-stt "
                      "(EOF read -> final text), finalize_wall_s measured by the caller (EOF -> final JSON line)",
            "stream_fast": "same plus the fastResults reporting option (--fast)",
            "wer": "word edit distance / reference words after lowercasing, stripping punctuation and "
                   "apostrophes, hyphens -> spaces, digits/times/% -> words (incl. colon-less times after at/until/by: "
                   "'at 930' -> 'at nine thirty'), ÷/× -> divided by/times, p.m./I.B. -> pm/ib, x.com -> x dot com",
        },
        "env": {"macos": platform.mac_ver()[0], "machine": platform.machine(), "date": time.strftime("%Y-%m-%d"),
                "check": check},
        "clips": rows,
    }
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
