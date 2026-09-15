#!/usr/bin/env bash
# Standalone scan cron: seals snapshots + refreshes the regime record so the
# proposer/verifier/canary/replay data chain never starves. stdout is huge, so
# it is redirected to a file (a no_agent cron delivers stdout verbatim);
# silent on success, one line on failure so the cron error is visible.
set -u
ROOT="${TRADING_SYSTEM_ROOT:-/opt/data/trading_system}"
LOG="${TMPDIR:-/tmp}/scan_cron_err.log"
python3 "$ROOT/scripts/supervisor.py" scan > "$ROOT/state/scan_last.json" 2>"$LOG"
code=$?
if [ $code -ne 0 ]; then
  echo "supervisor scan failed exit=$code: $(head -c 300 "$LOG")"
fi
exit $code
