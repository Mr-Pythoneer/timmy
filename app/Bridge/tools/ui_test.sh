#!/bin/bash
# Hidden UI tests of the built app. Every copy runs isolated (own socket and log, no hotkeys, transparent), beside the
# installed Timmy, and only the copies started here are stopped.   tools/ui_test.sh [bar|calm|panel|confirm|drag|shots|settings|phone|glass|solid|film-text|film-voice|crash|close]…
cd "$(dirname "$0")/.." || exit 1
OUT="${TIMMY_UI_OUT:-$(mktemp -d /tmp/timmy-ui.XXXX)}"; mkdir -p "$OUT"
APP=build/Timmy.app/Contents/MacOS/Timmy
one() {
    local name=$1 done_re="selftest: done" fc="" log="$OUT/$1.log" dir; dir=$(mktemp -d /tmp/tui.XXXXXX); local sock="$dir/core.sock"; rm -f "$log"      # a private folder: the core refuses a shared one
    local args=(-coreSocket "$sock" -debugOffscreen YES -debugIsolated YES -debugLog "$log" -onboardingDone YES)
    local ask="Sign in to my Fernhill account and tell me my points balance"
    case $name in
        bar|calm) python3 tools/fake_core.py --socket "$sock" --scenario answer --step 0.4 >"$OUT/$name.core" 2>&1 & fc=$!
            args+=(-debugAsk "what is on today" -debugSelfTest bar)
            [ "$name" = calm ] && args+=(-debugReduceMotion YES -debugReduceTransparency YES) ;;
        panel|confirm) local sc=browser; [ "$name" = confirm ] && sc=confirm
            python3 tools/fake_core.py --socket "$sock" --scenario $sc ${TIMMY_UI_FRAMES:+--frames "$TIMMY_UI_FRAMES"} >"$OUT/$name.core" 2>&1 & fc=$!
            args+=(-debugAsk "$ask" -debugPanelShots "$OUT/$name" -debugSelfTest "$name") ;;
        crash) python3 tools/fake_core.py --socket "$sock" --scenario crash --step 0.5 >"$OUT/$name.core" 2>&1 & fc=$!   # then the real core takes over, no model
            args+=(-debugAsk "what is on today" -debugSelfTest crash) ;;
        close) python3 tools/fake_core.py --socket "$sock" --scenario answer --step 0.8 >"$OUT/$name.core" 2>&1 & fc=$!   # then the real core, no model
            args+=(-debugAsk "what is on today" -debugSelfTest close) ;;
        drag) args+=(-debugShow drag-test) ;;
        shots) args+=(-debugShow bar-shots -debugSnapshot "$OUT/shots"); done_re="shots done" ;;
        settings) echo '{"calendar":"ledger","notes":"Trilium Notes","names":{"homework site":"https://example.com","my game":"Steam"}}' >"$dir/defaults.json"
            args+=(-debugShow settings-apps -debugSnapshot "$OUT/settings.png"); done_re="shots done" ;;
        phone) args+=(-debugShow settings-phone -debugSnapshot "$OUT/phone.png"); done_re="shots done" ;;
        glass|solid) args+=(-debugShow glass -debugSnapshot "$OUT/$name"); done_re="shots done"
            [ "$name" = solid ] && args+=(-debugReduceTransparency YES) ;;
        film-text|film-voice) local quiet=; [ "$name" = film-text ] && quiet=--silent      # film one at a time
            python3 tools/fake_core.py --socket "$sock" --scenario answer --step 0.9 $quiet >"$OUT/$name.core" 2>&1 & fc=$!
            args+=(-debugRecord "$OUT/$name.mp4" -debugRecordSeconds 11 -voiceDryRun YES); done_re="stage: rec.*ed"
            [ "$name" = film-text ] && args+=(-debugStageInput YES) || args+=(-debugStageVoice YES) ;;
        *) echo "unknown test $name"; return 1 ;;
    esac
    sleep 0.7
    "$APP" "${args[@]}" >"$OUT/$name.out" 2>&1 & local app=$!
    for _ in $(seq 1 120); do sleep 0.5; grep -q "$done_re" "$log" 2>/dev/null && break; kill -0 $app 2>/dev/null || break; done
    local ended=no; grep -q "$done_re" "$log" 2>/dev/null && ended=yes
    kill $app $fc 2>/dev/null; wait $app $fc 2>/dev/null; rm -rf "$dir"
    echo "$name: $(grep -c 'selftest: PASS' "$log") pass, $(grep -c 'selftest: FAIL' "$log") fail, finished=$ended"
    grep -E "selftest: FAIL|bar stats|glass:" "$log" | cut -c 1-300
    return 0
}
for t in "${@:-bar}"; do one "$t" & done
wait
echo "output in $OUT"
