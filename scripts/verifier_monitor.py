#!/usr/bin/env python3
"""Hermes monitor for v2 proposals stored in state/runtime.sqlite3."""
import os
import sys
from pathlib import Path
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Store

def find_pending_proposals():
    store = Store(ROOT)
    try:
        return sorted(r["proposal"]["proposal_id"] for r in store.all("proposal") if r.get("state") == "pending")
    finally:
        store.close()

if __name__ == "__main__":
    print("\n".join(find_pending_proposals()))
