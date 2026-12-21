#!/bin/bash
# Synthetic STT test clips for the Phase 5 A/B (Apple SpeechTranscriber vs whisper.cpp).
# Speaks ~22 assistant-style requests with 3 macOS `say` voices and writes
# 16 kHz mono Int16 WAVs plus clips.json ([{file, text, voice}]) to
# ~/timmy-sandbox/voice-clips/ (outside the repo; no microphone, nothing recorded).
#
#   eval/voice/make_clips.sh            # (re)generate everything
#   CLIPS_DIR=/some/dir eval/voice/make_clips.sh
#
# `text` is the expected transcript written as spoken words; scorers normalise
# digits/times/% in the hypothesis to words before computing WER.
set -euo pipefail

OUT="${CLIPS_DIR:-$HOME/timmy-sandbox/voice-clips}"
mkdir -p "$OUT"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

VOICES=("Samantha" "Daniel" "Eddy (English (US))")
VTAGS=("samantha" "daniel" "eddy")

PHRASES=(
  "what's my battery at"
  "text mom I'll be twelve minutes late"
  "schedule a meeting at nine thirty tomorrow"
  "find my IB physics textbook"
  "check my email"
  "set a timer for twenty five minutes"
  "what's the weather like in Boston today"
  "open Safari and go to github dot com"
  "remind me to call Grandma at five pm"
  "turn the volume down to thirty percent"
  "play some lo fi music on Spotify"
  "how much free space is on my disk"
  "clean up the junk in my downloads folder"
  "what time is it in Tokyo"
  "send Jake a message saying the game starts at seven fifteen"
  "add milk eggs and bread to my shopping list"
  "what's two hundred forty divided by six"
  "hey Timmy take a screenshot of this window"
  "turn on do not disturb for an hour"
  "what's on my calendar for Friday"
  "rename the file to final report version two"
  "how do I say thank you in Spanish"
)

installed="$(say -v '?')"
for v in "${!VOICES[@]}"; do
  grep -qF "${VOICES[$v]} " <<<"$installed" || { echo "voice not installed: ${VOICES[$v]}" >&2; exit 1; }
done

json="["
sep=""
n=0
for i in "${!PHRASES[@]}"; do
  text="${PHRASES[$i]}"
  for v in "${!VOICES[@]}"; do
    name="$(printf 'c%02d_%s.wav' $((i + 1)) "${VTAGS[$v]}")"
    say -v "${VOICES[$v]}" -o "$TMP/x.aiff" "$text"
    afconvert -f WAVE -d LEI16@16000 -c 1 "$TMP/x.aiff" "$OUT/$name"
    json+="$sep$(python3 -c 'import json,sys; print(json.dumps({"file": sys.argv[1], "text": sys.argv[2], "voice": sys.argv[3]}))' "$name" "$text" "${VOICES[$v]}")"
    sep=$',\n '
    n=$((n + 1))
  done
done
printf '%s]\n' "$json" > "$OUT/clips.json"
echo "wrote $n clips + clips.json to $OUT"
