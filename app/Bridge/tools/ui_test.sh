#!/bin/bash
# Hidden UI tests of the built app. Every copy runs isolated (own socket and log, no hotkeys, transparent), beside the
# installed Timmy, and only the copies started here are stopped.   tools/ui_test.sh [bar|calm|panel|confirm|drag|shots]…
cd "$(dirname "$0")/.." || exit 1
OUT="${TIMMY_UI_OUT:-$(mktemp -d /tmp/timmy-ui.XXXX)}"; mkdir -p "$OUT"
APP=build/Timmy.app/Contents/MacOS/Timmy
one() {
    local name=$1 done_re="selftest: done" fc="" log="$OUT/$1.log" sock="/tmp/tui-$$-$1.sock"; rm -f "$log"
    local args=(-coreSocket "$sock" -debugOffscreen YES -debugIsolated YES -debugLog "$log" -onboardingDone YES)
    local ask="Sign in to my Fernhill account and tell me my points balance"
    case $name in
        bar|calm) python3 tools/fake_core.py --socket "$sock" --scenario answer --step 0.4 >"$OUT/$name.core" 2>&1 & fc=$!
            args+=(-debugAsk "what is on today" -debugSelfTest bar)
            [ "$name" = calm ] && args+=(-debugReduceMotion YES -debugReduceTransparency YES) ;;
        panel|confirm) local sc=browser; [ "$name" = confirm ] && sc=confirm
            python3 tools/fake_core.py --socket "$sock" --scenario $sc ${TIMMY_UI_FRAMES:+--frames "$TIMMY_UI_FRAMES"} >"$OUT/$name.core" 2>&1 & fc=$!
            args+=(-debugAsk "$ask" -debugPanelShots "$OUT/$name" -debugSelfTest "$name") ;;
        drag) args+=(-debugShow drag-test) ;;
        shots) args+=(-debugShow bar-shots -debugSnapshot "$OUT/shots"); done_re="shots done" ;;
        *) echo "unknown test $name"; return 1 ;;
    esac
    sleep 0.7
    "$APP" "${args[@]}" >"$OUT/$name.out" 2>&1 & local app=$!
    for _ in $(seq 1 120); do sleep 0.5; grep -q "$done_re" "$log" 2>/dev/null && break; kill -0 $app 2>/dev/null || break; done
    local ended=no; grep -q "$done_re" "$log" 2>/dev/null && ended=yes
    kill $app $fc 2>/dev/null; wait $app $fc 2>/dev/null; rm -f "$sock"
    echo "$name: $(grep -c 'selftest: PASS' "$log") pass, $(grep -c 'selftest: FAIL' "$log") fail, finished=$ended"
    grep -E "selftest: FAIL|bar stats" "$log" | cut -c 1-300
    return 0
}
for t in "${@:-bar}"; do one "$t" & done
wait
echo "output in $OUT"
