#!/usr/bin/env bash
# Daily job: run the monitor, then back up the database.
# Run by launchd (see scripts/com.jobwatch.daily.plist). Output goes to
# logs/run.log.

set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs

# Is the internet reachable? Checks DNS and HTTPS in one go, using Apple's own
# connectivity-test page. Tries every 30 s for up to 5 minutes, because after a
# wake from sleep the network can take a little while to come up.
network_ok() {
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if curl -sS --max-time 10 -o /dev/null https://www.apple.com/library/test/success.html 2>/dev/null; then
      return 0
    fi
    echo "network check: attempt $attempt failed, waiting 30 s"
    sleep 30
  done
  return 1
}

{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S')"
  if network_ok; then
    python3 -m jobwatch.run
    echo "monitor exit code: $?"
  else
    echo "NO NETWORK: internet unreachable for 5 minutes, monitor skipped."
    echo "  Default route: $(route -n get default 2>&1 | awk '/interface:/{print $2}')"
    echo "  Check System Settings > Network (e.g. an Ethernet cable with no internet)."
  fi
  python3 -m jobwatch.backup
} >> logs/run.log 2>&1

# Keep the log from growing forever: trim to the last 5000 lines
tail -n 5000 logs/run.log > logs/run.log.tmp && mv logs/run.log.tmp logs/run.log
