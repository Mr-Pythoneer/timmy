#!/bin/bash
# Install Timmy.app into ~/Applications (never /Applications, no sudo) and start it.
#
#   app/Bridge/install.sh              # build.sh, then install and open
#   app/Bridge/install.sh --no-build   # install the existing build/Timmy.app
#   app/Bridge/install.sh --no-open    # install but don't start it
#
# A running Timmy (or the old faceless "Timmy Bridge", same bundle id and
# socket) is asked to quit first (SIGTERM: it removes its socket). The app
# registers itself as a login item (SMAppService.mainApp) when it starts from
# ~/Applications with "Start Timmy when I log in" on (the default).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$HERE/build/Timmy.app"
DEST_DIR="$HOME/Applications"
DEST="$DEST_DIR/Timmy.app"
BUILD=1
OPEN=1
for a in "$@"; do
    case "$a" in
        --no-build) BUILD=0 ;;
        --no-open) OPEN=0 ;;
        *) echo "usage: $0 [--no-build] [--no-open]" >&2; exit 2 ;;
    esac
done

if [[ $BUILD == 1 ]]; then "$HERE/build.sh"; fi
[[ -d "$SRC" ]] || { echo "error: $SRC not found (run build.sh)" >&2; exit 1; }

for exe in Timmy TimmyBridge; do
    for pid in $(pgrep -x "$exe" || true); do
        echo "==> stopping $exe (pid $pid)"
        kill -TERM "$pid" 2>/dev/null || true
        for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
        if kill -0 "$pid" 2>/dev/null; then echo "error: $exe (pid $pid) did not quit" >&2; exit 1; fi
    done
done

echo "==> installing $DEST"
mkdir -p "$DEST_DIR"
rm -rf "$DEST"
ditto "$SRC" "$DEST"
codesign --verify --deep --strict "$DEST"
LSREGISTER=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
[[ -x "$LSREGISTER" ]] && "$LSREGISTER" -f "$DEST" || true

if [[ $OPEN == 1 ]]; then
    echo "==> open $DEST"
    open "$DEST"
fi
echo "$DEST"
