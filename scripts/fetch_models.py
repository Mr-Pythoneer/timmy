#!/usr/bin/env python3
"""Download and verify the models in config/models.manifest.json.

Why a script and not `huggingface-cli`: we want each file's size and SHA-256
checked against what Hugging Face/GitHub publish, a resumable download, and a
lock file (MANIFEST.lock.json) recording exactly what is on disk and when.

Stdlib only, so it runs before the Python environment exists.

    python3 scripts/fetch_models.py --dry-run  # list what would be fetched
    python3 scripts/fetch_models.py            # fetch what Timmy uses (entries marked "needed")
    python3 scripts/fetch_models.py --all      # also the models it was compared with
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "config" / "models.manifest.json"


def hf_tree(repo: str) -> dict[str, dict]:
    url = f"https://huggingface.co/api/models/{repo}/tree/main"
    with urllib.request.urlopen(url, timeout=60) as r:
        return {f["path"]: f for f in json.load(r) if f.get("type") == "file"}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_for(url: str, prefix: str, cache: dict) -> tuple[str, int | None]:
    """Full sha256 + size. For HF files, ask the API and check the manifest prefix."""
    if "huggingface.co/" in url and "/resolve/main/" in url:
        repo, fname = url.split("huggingface.co/")[1].split("/resolve/main/")
        tree = cache.setdefault(repo, hf_tree(repo))
        info = tree[fname]
        full = info["lfs"]["oid"]
        if not full.startswith(prefix):
            raise SystemExit(f"manifest hash prefix mismatch for {fname}: {prefix} vs {full}")
        return full, info["size"]
    return prefix, None  # GitHub release: manifest already holds the full hash


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    # curl: -C - resumes a partial file, --fail turns HTTP errors into exit codes.
    subprocess.run(["curl", "-L", "--fail", "--retry", "5", "-C", "-", "-o", str(part), url], check=True)
    part.rename(dest)


def ensure(dest: Path, sha: str, size: int | None, fetch, lock: list, meta: dict, dry: bool) -> None:
    if dest.exists() and (size is None or dest.stat().st_size == size) and sha256(dest) == sha:
        print(f"ok (already verified)  {dest}")
    elif dry:
        print(f"would fetch  {dest}  ({(size or 0)/1e9:.2f} GB)")
        return
    else:
        fetch()
        got = sha256(dest)
        if got != sha or (size is not None and dest.stat().st_size != size):
            dest.unlink()
            raise SystemExit(f"VERIFY FAILED {dest}: sha {got} != {sha}")
        print(f"verified  {dest}")
    lock.append({**meta, "path": str(dest), "sha256": sha, "bytes": dest.stat().st_size})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="also fetch backups and models that lost a comparison")
    args = ap.parse_args()

    m = json.loads(MANIFEST.read_text())
    root = Path(m["root"]).expanduser()
    cache: dict = {}
    lock: list = []

    for c in m.get("local_copies", []) if args.all else []:
        dest = root / c["dest"]
        srcs = glob.glob(c["src"])
        fname = Path(c["src"]).name
        info = cache.setdefault(c["verify_repo"], hf_tree(c["verify_repo"]))[fname]
        if not srcs and not dest.exists():
            print(f"SKIP local copy, source missing (SSD unplugged?): {c['src']}")
            continue
        ensure(dest, info["lfs"]["oid"], info["size"],
               lambda: (dest.parent.mkdir(parents=True, exist_ok=True), shutil.copy2(srcs[0], dest)),
               lock, {"source": f"local copy of {c['verify_repo']}/{fname}", "license": c["license"]}, args.dry_run)

    for f in m["files"]:
        if f.get("retired") or not (f.get("needed") or args.all):
            continue
        dest = root / f["dest"]
        sha, size = expected_for(f["url"], f["sha256"], cache)
        ensure(dest, sha, size, lambda: download(f["url"], dest), lock,
               {"source": f["url"], "license": f["license"]}, args.dry_run)

    for s in m.get("snapshots", []) if args.all else []:
        if s.get("retired"):
            continue
        tree = cache.setdefault(s["repo"], hf_tree(s["repo"]))
        for fname, info in tree.items():
            if fname in s.get("exclude", []) or fname == ".gitattributes":
                continue
            dest = root / s["dest"] / fname
            url = f"https://huggingface.co/{s['repo']}/resolve/main/{fname}"
            lfs = info.get("lfs")
            if lfs:
                ensure(dest, lfs["oid"], info["size"], lambda: download(url, dest), lock,
                       {"source": url, "license": s["license"]}, args.dry_run)
            elif args.dry_run:
                print(f"would fetch  {dest}  (small file)")
            else:  # small git-stored file: size check only (HF gives a git blob id, not sha256)
                if not (dest.exists() and dest.stat().st_size == info["size"]):
                    download(url, dest)
                if dest.stat().st_size != info["size"]:
                    raise SystemExit(f"size mismatch {dest}")
                lock.append({"source": url, "license": s["license"], "path": str(dest), "bytes": info["size"]})

    if not args.dry_run:
        out = root / "MANIFEST.lock.json"
        if out.exists():        # keep what an earlier --all recorded
            have = {x["path"] for x in lock}
            lock += [x for x in json.loads(out.read_text())["files"] if x["path"] not in have and Path(x["path"]).exists()]
        out.write_text(json.dumps({"verified_at": dt.datetime.now().isoformat(timespec="seconds"),
                                   "files": lock}, indent=2) + "\n")
        total = sum(x["bytes"] for x in lock)
        print(f"\nDone: {len(lock)} files, {total/1e9:.2f} GB, lock written to {out}")


if __name__ == "__main__":
    sys.exit(main())
