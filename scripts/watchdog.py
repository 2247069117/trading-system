#!/usr/bin/env python3
"""Independent liveness and exchange-state watchdog for unattended Hermes runs."""
import argparse
import json
import os
import time
from pathlib import Path

from alert import emit
from common import ROOT, Store, load_config, read_json, state_lock, utcnow
from executor import Engine
from okx import OKX


def run_once(root=ROOT):
    config = load_config(root)
    store = Store(root)
    try:
        health_path = Path(root) / "state" / "health.json"
        health = read_json(health_path) if health_path.exists() else None
        now = time.time()
        heartbeat_age = None if not health else now - __import__("common").timestamp(health["at"])
        max_age = max(60, int(config["poll_seconds"]) * 4)
        if health is None or heartbeat_age is None or heartbeat_age > max_age or health.get("ok") is False:
            reason = "missing heartbeat" if health is None else "stale or failed heartbeat"
            emit(store, "critical", "supervisor_heartbeat", reason,
                 {"age_seconds": heartbeat_age, "max_age_seconds": max_age})
            with state_lock(root):
                Engine(store, None, config).halt(reason)
            return {"ok": False, "reason": reason}
        exchange = OKX(config)
        engine = Engine(store, exchange, config)
        try:
            reconciled = engine.reconcile_account()
        except Exception as exc:
            emit(store, "critical", "exchange_health", "exchange reconciliation failed", {"error": str(exc)[:300]})
            with state_lock(root):
                engine.halt("exchange reconciliation failed")
            return {"ok": False, "reason": "exchange reconciliation failed"}
        if not reconciled:
            emit(store, "critical", "orphan_state", "exchange state does not match local execution")
            return {"ok": False, "reason": "orphan_state"}
        active = engine.active()
        if active and active.get("mode") != config["mode"]:
            emit(store, "critical", "mode_mismatch", "execution mode differs from policy")
            with state_lock(root):
                engine.halt("execution mode differs from policy")
            return {"ok": False, "reason": "mode_mismatch"}
        return {"ok": True, "heartbeat_age": heartbeat_age, "active": active["id"] if active else None,
                "halt": store.get("runtime", "halt")}
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="poll continuously")
    args = parser.parse_args()
    if args.run:
        while True:
            print(json.dumps(run_once(), ensure_ascii=False), flush=True)
            time.sleep(load_config()["poll_seconds"] * 2)
    else:
        result = run_once()
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0 if result["ok"] else 1)
