#!/bin/bash
# Re-run every check, for example after changing a model or a prompt.
#   scripts/bench.sh quick            code tests only, no model: about 2 minutes
#   scripts/bench.sh evals [tag]      the model suites and the gate: about 45 minutes with the GPU busy
#   scripts/bench.sh all [tag]        both
#   scripts/bench.sh soak             leaks, the browser, the idle app, closing, memory, then 15 minutes with the real models
# Nothing opens on screen, nothing is played, and the installed Timmy keeps running.
cd "$(dirname "$0")/.." || exit 1
ROOT=$PWD; MODE=${1:-quick}; TAG=${2:-$(date +%H%M)}; LOG=$(mktemp -d /tmp/timmy-bench.XXXXXX); FAIL=0
export PLAYWRIGHT_BROWSERS_PATH=~/.timmy/ms-playwright

quick() {
    cd "$ROOT/core" || exit 1
    # Four independent groups at the same time.
    ls tests/test_*.py >"$LOG/all"
    grep test_browser "$LOG/all" >"$LOG/g1"
    grep -E "polic|remember|sensitive|untrust" "$LOG/all" >"$LOG/g2"
    grep -vE "test_browser|polic|remember|sensitive|untrust" "$LOG/all" | grep -E "ipc|voice|stream|tool|agent|session" >"$LOG/g3"
    cat "$LOG"/g[123] >"$LOG/done"; grep -vxFf "$LOG/done" "$LOG/all" >"$LOG/g4"
    local pids=()
    for g in 1 2 3 4; do
        # shellcheck disable=SC2046
        (uv run pytest -q -p no:cacheprovider $(cat "$LOG/g$g") >"$LOG/t$g" 2>&1; r=$?
         echo "core tests, group $g: $(tail -1 "$LOG/t$g")"; grep -E "^(FAILED|ERROR)" "$LOG/t$g"; exit $r) & pids+=($!)
    done
    for p in "${pids[@]}"; do wait "$p" || FAIL=1; done
    cd "$ROOT/app/Bridge" || exit 1
    [ -x build/Timmy.app/Contents/MacOS/Timmy ] || ./build.sh >"$LOG/build" 2>&1 || { echo "app build failed: $LOG/build"; FAIL=1; }
    (swift test --scratch-path build/.swiftpm-test >"$LOG/swift" 2>&1; r=$?; echo "app unit tests:$(grep Executed "$LOG/swift" | tail -1)"; exit $r) & local sw=$!
    TIMMY_UI_OUT=$LOG/ui tools/ui_test.sh bar calm panel confirm drag crash close settings | tee "$LOG/ui.txt" | grep -v "bar stats"
    wait $sw || FAIL=1
    # Every test must finish, with passes and without a failure.
    [ "$(grep -cE ': [1-9][0-9]* pass, 0 fail, finished=yes' "$LOG/ui.txt")" = 8 ] || FAIL=1
    cd "$ROOT" || exit 1
}

evals() {
    cd "$ROOT/core" || exit 1
    # One at a time: they share one model, and two would not fit in memory.
    local os="uv run python ../eval/os/run_eval.py" web="uv run --group browser python ../eval/web/run_web_eval.py" ids
    $os --suite all --tag "$TAG" >"$LOG/os" 2>&1; echo "Mac suites done"
    $web --suite all --tag "$TAG" >"$LOG/web" 2>&1; echo "web suites done"
    ids=$(python3 ../eval/gate.py --tag "$TAG" --list-failed os-eval);  [ -n "$ids" ] && $os --suite normal --only "$ids" --repeats 2 --tag "$TAG-retry" >"$LOG/os2" 2>&1
    ids=$(python3 ../eval/gate.py --tag "$TAG" --list-failed web-eval); [ -n "$ids" ] && $web --suite normal --only "$ids" --repeats 2 --tag "$TAG-retry" >"$LOG/web2" 2>&1
    python3 ../eval/gate.py --tag "$TAG" --retry-tag "$TAG-retry" || FAIL=1
    cd "$ROOT" || exit 1
}

case $MODE in
    quick) quick ;;
    evals) evals ;;
    all) quick; evals ;;
    soak) cd core || exit 1
          uv run python ../eval/soak/soak.py idle || FAIL=1
          uv run python ../eval/soak/soak.py code & c=$!; uv run --group browser python ../eval/soak/soak.py browser || FAIL=1; wait $c || FAIL=1
          uv run python ../eval/soak/soak.py close || FAIL=1
          uv run python ../eval/soak/soak.py full || FAIL=1
          uv run python ../eval/soak/soak.py live || FAIL=1 ;;
    *) sed -n 2,7p "$0"; exit 2 ;;
esac
echo "logs: $LOG"
[ $FAIL = 0 ] && echo "ALL GREEN" || echo "NOT GREEN"
exit $FAIL
