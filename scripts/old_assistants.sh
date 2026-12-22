#!/bin/bash
# Switch the assistants that Timmy replaces off, or on again. Nothing is deleted (DECISIONS D-17, D-55).
#   scripts/old_assistants.sh status
#   scripts/old_assistants.sh off     stop OpenClaw's gateway and keep it from starting at login
#   scripts/old_assistants.sh on      undo that
# Bob (~/prowl) and Jarvis (~/voice-assistant) have no login item and no running process, so there is nothing to switch.
LABEL=ai.openclaw.gateway; PLIST=~/Library/LaunchAgents/$LABEL.plist; ME=gui/$(id -u)
status() {
    launchctl print "$ME/$LABEL" >/dev/null 2>&1 && echo "OpenClaw gateway: loaded" || echo "OpenClaw gateway: not loaded"
    launchctl print-disabled "$ME" | grep -q "\"$LABEL\" => disabled" && echo "starts at login: no" || echo "starts at login: yes"
    for p in prowl voice-assistant; do
        pgrep -f "$HOME/$p/" >/dev/null && echo "$p: something is running" || echo "$p: nothing running"
    done
}
case $1 in
    off) launchctl disable "$ME/$LABEL"; launchctl bootout "$ME/$LABEL"; sleep 2; status ;;
    on) launchctl enable "$ME/$LABEL"; launchctl bootstrap "$ME" "$PLIST"; sleep 2; status ;;
    status) status ;;
    *) sed -n 2,6p "$0"; exit 2 ;;
esac
