#!/usr/bin/env bash
# Put the Mac to sleep after the scheduled run, but only if nobody is using it.
#
# "Using it" means any of:
#   1. a key, click or scroll in the last IDLE_MINUTES minutes (pointer movement ignored)
#   2. an SSH session is open (with or without a terminal)
#   3. an app is holding the Mac awake (download, video call, a Claude Code
#      session, etc.) - read from `pmset -g assertions`
#
# Usage:  scripts/sleep_if_idle.sh            decide, and sleep if idle
#         scripts/sleep_if_idle.sh --dry-run  only print the decision

set -uo pipefail
IDLE_MINUTES=10
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

reasons=()

# 1. Seconds since a key press, mouse click or scroll (physical input only;
#    SSH typing does not count here, which is why check 2 exists).
#    Pointer MOVEMENT is deliberately ignored: some pointing devices (a
#    trackball, for one) jitter and send movement every second or so, which would make the Mac
#    look permanently in use. Uses macOS's per-event-type idle timer
#    (CGEventSourceSecondsSinceLastEventType) through Python's built-in ctypes.
idle_secs=$(python3 - <<'PY' 2>/dev/null
import ctypes, ctypes.util
cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
f = cg.CGEventSourceSecondsSinceLastEventType
f.restype, f.argtypes = ctypes.c_double, [ctypes.c_int, ctypes.c_uint32]
# 10 key down, 12 modifier key, 1/3/25 left/right/other click, 22 scroll
print(int(min(f(1, t) for t in (10, 12, 1, 3, 25, 22))))
PY
)
if [[ -z "$idle_secs" ]]; then
  # Python check failed: fall back to the all-input timer (stays awake if the
  # mouse is jittering, which is the safe direction to be wrong in)
  idle_secs=$(ioreg -c IOHIDSystem | awk '/HIDIdleTime/ {print int($NF/1000000000); exit}')
fi
if (( idle_secs < IDLE_MINUTES * 60 )); then
  reasons+=("keyboard/click used ${idle_secs}s ago")
fi

# 2. SSH sessions. Each open session has a process named "sshd: user@ttys003"
#    (interactive) or "sshd: user@notty" (no terminal, e.g. an editor or app
#    connected over SSH). `who` only lists the first kind, so look at processes.
#    Newer macOS may name it "sshd-session". "[priv]"/"[listener]" are not sessions.
remote=$(ps -axo command | grep -E '^sshd(-session)?: [^ ]+@' || true)
if [[ -n "$remote" ]]; then
  reasons+=("SSH session(s): $(echo "$remote" | awk '{print $2}' | sort | uniq -c | awk '{print $2" x"$1}' | tr '\n' ' ')")
fi

# 3. Apps asking the Mac not to sleep. Ignore macOS's own permanent ones:
#    powerd ("prevent sleep while display is on", external drives) and
#    WindowServer (just records mouse/keyboard activity, covered by check 1).
holders=$(pmset -g assertions | awk '
  /^Listed by owning process:/ {on=1; next}
  /^Kernel Assertions:/        {on=0}
  on && /^ *pid [0-9]+\(/ {
    match($0, /\([^)]*\)/); owner = substr($0, RSTART+1, RLENGTH-2)
    if (owner == "powerd" || owner == "WindowServer") next
    if ($0 ~ /PreventUserIdleSystemSleep|PreventSystemSleep|PreventUserIdleDisplaySleep|NoIdleSleepAssertion/)
      print owner
  }' | sort -u | tr '\n' ' ')
if [[ -n "$holders" ]]; then
  reasons+=("kept awake by: $holders")
fi

stamp=$(date '+%Y-%m-%d %H:%M:%S')
if (( ${#reasons[@]} > 0 )); then
  echo "$stamp sleep check: staying awake - ${reasons[*]}"
  exit 0
fi

echo "$stamp sleep check: idle, going to sleep"
(( DRY_RUN )) && { echo "(dry run - not sleeping)"; exit 0; }
pmset sleepnow
