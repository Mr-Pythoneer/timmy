#!/bin/bash
# Phase 7 acceptance demo: watch a browser task live in the panel, take over at a mock login page,
# hand back, see Timmy resume.
#
#   eval/panel/demo_takeover.sh          # starts the mock site on 127.0.0.1:8799 and a core allowed to visit it
#   (then, in Timmy: double-tap ⌘ and type the request it prints)
#   Ctrl-C stops both.
#
# The core uses a demo config (your ~/.timmy/config.yaml + safety.domains.allow 127.0.0.1:8799), on the normal
# socket, so Timmy.app connects to it. Any running core is asked to shut down first.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PORT="${PORT:-8799}"
CFG="$(mktemp -t timmy-demo).yaml"
trap 'kill $SITE $CORE 2>/dev/null; rm -f "$CFG"' EXIT INT TERM

cd "$ROOT/core"
uv run timmy-core client --shutdown >/dev/null 2>&1 || true
uv run python - "$CFG" "$PORT" <<'PY'
import sys, yaml
from pathlib import Path
src = Path("~/.timmy/config.yaml").expanduser()
data = yaml.safe_load(src.read_text()) if src.exists() else {}
data = data or {}
dom = data.setdefault("safety", {}).setdefault("domains", {})
dom["allow"] = list(dom.get("allow") or []) + [f"127.0.0.1:{sys.argv[2]}"]
Path(sys.argv[1]).write_text(yaml.safe_dump(data))
PY
uv run python "$ROOT/eval/web/server.py" --port "$PORT" --demo-login > /dev/null 2>&1 & SITE=$!
uv run timmy-core serve --config "$CFG" --idle-exit "${IDLE:-14400}" & CORE=$!
sleep 2
echo
echo "Mock site: http://127.0.0.1:$PORT/   (any name and password work; nothing is real)"
echo "In Timmy (double-tap ⌘), type:"
echo "  Sign in to my Fernhill account at http://127.0.0.1:$PORT/login.html and tell me my points balance."
echo
wait $CORE
