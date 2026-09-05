#!/usr/bin/env python3
"""Compatibility entry point: v2 emergency handling lives in supervisor.tick()."""
import os
import subprocess
import sys
from pathlib import Path
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()

if __name__ == "__main__":
    # Do not call an unversioned okx CLI or read v1 active_execution.json.
    result = subprocess.run([sys.executable, str(ROOT / "scripts" / "supervisor.py"), "tick"],
                            cwd=ROOT, env=os.environ.copy(), text=True)
    raise SystemExit(result.returncode)
