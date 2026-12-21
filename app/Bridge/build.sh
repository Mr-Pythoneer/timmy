#!/bin/bash
# Build "Timmy.app" (release, arm64) into app/Bridge/build/ and sign it
# with the Apple Development identity and the hardened runtime (DECISIONS D-15).
# app/Bridge/install.sh copies it to ~/Applications/Timmy.app.
#
#   app/Bridge/build.sh            # build + sign + verify
#   TIMMY_SIGN_IDENTITY=<sha1|name> app/Bridge/build.sh   # pick another identity
#
# The bundle id io.github.mrpythoneer.timmy and the signing identity must stay
# fixed: TCC keys permission grants to the designated requirement, so changing
# either makes macOS forget Accessibility / Screen Recording / Input Monitoring.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
BUILD="$HERE/build"
APP="$BUILD/Timmy.app"
SCRATCH="$BUILD/.swiftpm"
EXE=Timmy

cd "$HERE"
echo "==> swift build (release, arm64)"
swift build -c release --arch arm64 --scratch-path "$SCRATCH" --product "$EXE"
BIN_DIR="$(swift build -c release --arch arm64 --scratch-path "$SCRATCH" --show-bin-path)"

if pgrep -x "$EXE" >/dev/null 2>&1; then
    echo "note: Timmy is running (pid $(pgrep -x "$EXE" | tr '\n' ' ')); it keeps the old binary until it quits."
fi

echo "==> assembling $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN_DIR/$EXE" "$APP/Contents/MacOS/$EXE"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"
printf 'APPL????' > "$APP/Contents/PkgInfo"
plutil -lint -s "$APP/Contents/Info.plist"

IDENTITY="${TIMMY_SIGN_IDENTITY:-}"
if [[ -z "$IDENTITY" ]]; then
    # Use the SHA-1 so a second "Apple Development" certificate can't make codesign ambiguous.
    IDENTITY="$(security find-identity -v -p codesigning | awk '/"Apple Development/ {print $2; exit}')"
fi
if [[ -z "$IDENTITY" ]]; then
    echo "error: no 'Apple Development' codesigning identity found (security find-identity -v -p codesigning)" >&2
    exit 1
fi

echo "==> codesign ($IDENTITY)"
codesign --force --options runtime --timestamp=none \
    --entitlements "$HERE/Timmy.entitlements" \
    --sign "$IDENTITY" "$APP"
codesign --verify --deep --strict "$APP"

echo "==> done"
codesign -dvv "$APP" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|Runtime Version|CodeDirectory)' || true
echo "$APP"
