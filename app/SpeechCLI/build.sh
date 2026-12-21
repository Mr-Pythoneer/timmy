#!/bin/bash
# Build timmy-stt (release, arm64) into app/SpeechCLI/build/ and sign it with the
# Apple Development identity and the hardened runtime, like app/Bridge/build.sh.
# Info.plist (bundle id io.github.mrpythoneer.timmy.stt + usage strings) is
# embedded in the binary's __TEXT,__info_plist section by the linker (Package.swift).
#
#   app/SpeechCLI/build.sh
#   TIMMY_SIGN_IDENTITY=<sha1|name> app/SpeechCLI/build.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
BUILD="$HERE/build"
SCRATCH="$BUILD/.swiftpm"
EXE=timmy-stt
OUT="$BUILD/$EXE"

cd "$HERE"
plutil -lint -s "$HERE/Info.plist"
echo "==> swift build (release, arm64)"
swift build -c release --arch arm64 --scratch-path "$SCRATCH" --product "$EXE"
BIN_DIR="$(swift build -c release --arch arm64 --scratch-path "$SCRATCH" --show-bin-path)"
cp "$BIN_DIR/$EXE" "$OUT"

IDENTITY="${TIMMY_SIGN_IDENTITY:-}"
if [[ -z "$IDENTITY" ]]; then
    IDENTITY="$(security find-identity -v -p codesigning | awk '/"Apple Development/ {print $2; exit}')"
fi
if [[ -z "$IDENTITY" ]]; then
    echo "error: no 'Apple Development' codesigning identity found (security find-identity -v -p codesigning)" >&2
    exit 1
fi

echo "==> codesign ($IDENTITY)"
codesign --force --options runtime --timestamp=none \
    --identifier io.github.mrpythoneer.timmy.stt \
    --sign "$IDENTITY" "$OUT"
codesign --verify --strict "$OUT"

echo "==> done"
codesign -dvv "$OUT" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|Runtime Version|Info.plist)' || true
echo "$OUT"
