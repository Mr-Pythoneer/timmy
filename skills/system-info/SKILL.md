---
name: system-info
description: "Battery, disk, memory, CPU, macOS. Use for any question about this Mac's own state: battery level, free space, RAM, load, uptime, version, running apps."
license: MIT
metadata:
  timmy:
    tools: [system_info, run_shell]
---
# System info

Start with `system_info` what=battery | memory | cpu | disk | apps | os | sound | appearance (or all). It answers most questions in one call: "what's using my memory" is memory, "why is my Mac slow or hot" is cpu and memory, "is dark mode on" is appearance.

Read-only shell commands for the rest (`run_shell`):
- battery detail: `pmset -g batt`
- free disk space on the data volume: `df -h /System/Volumes/Data`
- biggest folders in a place: `du -sh ~/Downloads/* | sort -rh | head -10`
- macOS version: `sw_vers`
- uptime and load: `uptime`
- CPU and memory snapshot: `top -l 1 -n 0 | head -10`
- memory pressure: `memory_pressure -Q`
- the hardware: `system_profiler SPHardwareDataType` (takes a few seconds)

Give the numbers with units and say what they mean in one line ("97%, charging, full in about 35 minutes"). Don't change settings (pmset, defaults write, networksetup) unless asked; those ask first anyway.
