#!/usr/bin/env bash
# Canary tick wrapper: runs the repo's deterministic canary simulation.
# TRADING_SYSTEM_ROOT overrides the checkout location.
set -u
ROOT="${TRADING_SYSTEM_ROOT:-/opt/data/trading_system}"
exec python3 "$ROOT/scripts/canary.py" tick
