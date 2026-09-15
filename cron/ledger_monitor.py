#!/usr/bin/env python3
"""Ledger reconciliation monitor: silent when the books agree, loud when they drift.

Runs the repo's deterministic `scripts/ledger.py` (no LLM, one API call) and prints
only when the local settlement no longer matches the exchange's own bills. Empty
stdout means "reconciled" and delivers nothing (watchdog pattern).

It runs from here rather than from inside the repo cron on purpose: the check exists
to catch the repo's own accounting being wrong, so it should not depend on the code
it audits for scheduling. Exit codes are mapped to one line of prose: 0 = ok,
1 = drift, 2 = window not fully covered (reported as unknown, never as healthy).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

# Portable: TRADING_SYSTEM_ROOT wins, then HERMES_HOME/trading_system, then the
# historical default. A new deployment only needs the env var set once.
HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", HERMES_HOME / "trading_system"))
ENV_FILE = Path(os.environ.get("HERMES_ENV_FILE", HERMES_HOME / ".env"))
VENV_PY = ROOT / ".venv" / "bin" / "python"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable


def environment():
    env = dict(os.environ)
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env.setdefault(key.strip(), value.strip())
    return env


def main():
    command = [PY, "scripts/ledger.py", "--json"]
    tolerance = os.environ.get("TRADING_LEDGER_TOLERANCE")
    if tolerance:
        command += ["--tolerance", tolerance]
    result = subprocess.run(command, cwd=ROOT, env=environment(),
                            capture_output=True, text=True, timeout=120)
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError:
        print("⚠️ 账本对账未能完成（无报告输出）")
        print((result.stdout[-300:] + result.stderr[-300:]).strip())
        return 0
    if report.get("severity") == "ok":
        return 0
    exchange, local = report["exchange"], report["local"]
    print(f"⚠️ 账本对账异常：{report['severity']}（自 {report['since'][:10]} 起）\n"
          f"本地结算 {local['total']:+.4f} USDT（{local['trades']} 笔）"
          f" vs 交易所账单 {exchange['total']:+.4f} USDT（{exchange['bills']} 笔）\n"
          f"漂移 {report['drift']:+.4f} USDT（阈值 ±{report['tolerance']}）")
    if report.get("note"):
        print(report["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
