#!/usr/bin/env bash
# What launchd runs each day at 17:05 (see com.jobwatch.daily.plist).
#   1. Run the monitor + backup, with `caffeinate -i` stopping the Mac from
#      sleeping until it finishes.
#   2. Then sleep the Mac, but only if nobody is using it.
# The Mac itself is woken at 17:00 by:  sudo pmset repeat wake MTWRFSU 17:00:00

set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs

/usr/bin/caffeinate -i /bin/bash scripts/daily.sh
/bin/bash scripts/sleep_if_idle.sh >> logs/run.log 2>&1
