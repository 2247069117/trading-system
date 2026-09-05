#!/usr/bin/env python3
"""Hermes monitor for v2 executions stored in state/runtime.sqlite3."""
import os
import sys
from pathlib import Path
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Store

def active_executions():
    store = Store(ROOT)
    try:
        return sorted(f"{r['id']}:{r['state']}" for r in store.all("execution") if r.get("state") != "closed")
    finally:
        store.close()

if __name__ == "__main__":
    print("\n".join(active_executions()))
