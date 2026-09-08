#!/usr/bin/env python3
"""Independent liveness and exchange-state watchdog for unattended Hermes runs."""
import argparse
import json
import os
import time
from pathlib import Path

from alert import emit
from common import ROOT, StateLockBusy, Store, load_config, read_json, state_lock, utcnow
from executor import Engine
from okx import OKX


def failure_threshold():
    try:
        value = int(os.environ.get("TRADING_WATCHDOG_FAILURE_THRESHOLD", "3"))
    except ValueError as exc:
        raise ValueError("TRADING_WATCHDOG_FAILURE_THRESHOLD must be an integer") from exc
    if not 1 <= value <= 10:
        raise ValueError("TRADING_WATCHDOG_FAILURE_THRESHOLD must be between 1 and 10")
    return value


def record_failure(store, kind, reason, details):
    previous = store.get("watchdog_failure", kind) or {}
    record = {"kind": kind, "count": int(previous.get("count", 0)) + 1,
              "reason": reason, "details": details, "last_failure_at": utcnow()}
    store.put("watchdog_failure", kind, record)
    store.event("watchdog_failure", record)
    return record


def clear_failure(store, kind):
    previous = store.get("watchdog_failure", kind)
    if not previous or not previous.get("count"):
        return
    record = {"kind": kind, "count": 0, "last_success_at": utcnow()}
    store.put("watchdog_failure", kind, record)
    store.event("watchdog_recovered", {"kind": kind, "failures": previous["count"]})


def transient_failure(store, root, config, kind, code, reason, details):
    threshold = failure_threshold()
    record = record_failure(store, kind, reason, details)
    count = record["count"]
    alert_details = {**details, "consecutive_failures": count, "failure_threshold": threshold}
    if count < threshold:
        emit(store, "warning", code, reason + "; grace period active", alert_details)
        return {"ok": False, "reason": reason, "failures": count, "threshold": threshold,
                "grace_remaining": threshold - count, "halted": False}

    emit(store, "critical", code, reason + "; failure threshold reached", alert_details)
    halted = store.get("runtime", "halt") is not None
    if not halted:
        try:
            # The circuit-breaker write must not wait for a trading tick that owns
            # runtime.lock. SQLite provides its own bounded writer serialization.
            Engine(store, None, config).halt(reason)
            halted = True
        except Exception as exc:
            # Keep the failure streak so the next watchdog poll retries the write.
            emit(store, "critical", "watchdog_halt_write_failed", "watchdog halt write failed",
                 {"error": str(exc)[:300], "reason": reason})
    return {"ok": False, "reason": reason, "failures": count, "threshold": threshold,
            "grace_remaining": 0, "halted": halted}


def run_once(root=ROOT):
    config = load_config(root)
    store = Store(root)
    try:
        engine = Engine(store, None, config)
        active = engine.active()
        health_path = Path(root) / "state" / "health.json"
        health = read_json(health_path) if health_path.exists() else None
        now = time.time()
        heartbeat_error = None
        try:
            heartbeat_age = None if not health else now - __import__("common").timestamp(health["at"])
        except (KeyError, TypeError, ValueError) as exc:
            heartbeat_age = None
            heartbeat_error = str(exc)[:300]
        base_max_age = max(60, int(config["poll_seconds"]) * 4)
        max_age = base_max_age * (2 if active else 1)
        heartbeat_failure = None
        if health is None or heartbeat_age is None or heartbeat_age > max_age or health.get("ok") is False:
            reason = "missing heartbeat" if health is None else "stale or failed heartbeat"
            heartbeat_failure = transient_failure(
                store, root, config, "heartbeat", "supervisor_heartbeat", reason,
                {"age_seconds": heartbeat_age, "max_age_seconds": max_age,
                 "base_max_age_seconds": base_max_age,
                 "active_execution": active["id"] if active else None,
                 "error": heartbeat_error})
            # An active exchange position still needs an independent protection
            # check when the supervisor heartbeat is stale or missing.
            if not active:
                return heartbeat_failure
        else:
            clear_failure(store, "heartbeat")
        exchange = OKX(config)
        engine = Engine(store, exchange, config)
        try:
            reconciled = engine.reconcile_account()
        except Exception as exc:
            return transient_failure(store, root, config, "reconciliation", "exchange_health",
                                     "exchange reconciliation failed", {"error": str(exc)[:300]})
        clear_failure(store, "reconciliation")
        if not reconciled:
            emit(store, "critical", "orphan_state", "exchange state does not match local execution")
            return {"ok": False, "reason": "orphan_state"}
        active = engine.active()
        protection = None
        if active:
            size = engine._position(active)
            if size and not engine.stop_is_verified(active, size):
                try:
                    # Serialize with the supervisor, then re-read both local and
                    # exchange state so an in-flight stop attachment wins the race.
                    with state_lock(root):
                        action = engine.close_unprotected()
                except StateLockBusy:
                    emit(store, "warning", "watchdog_protection_lock_busy",
                         "unprotected-position check deferred while supervisor owns runtime lock",
                         {"execution_id": active["id"], "quantity": str(size)})
                    return {"ok": False, "reason": "protection_check_deferred",
                            "active": active["id"],
                            "halted": store.get("runtime", "halt") is not None}
                except Exception as exc:
                    emit(store, "critical", "unprotected_close_failed",
                         "protective close failed or has an unknown exchange result",
                         {"execution_id": active["id"], "error": str(exc)[:300]})
                    return {"ok": False, "reason": "unprotected_close_failed",
                            "active": active["id"], "halted": True,
                            "error": str(exc)[:300]}
                if action["state"] in ("protected", "flat"):
                    # The supervisor completed protection (or the position closed)
                    # before the watchdog acquired the lock. Do not act on the
                    # stale first observation.
                    protection = action["state"]
                else:
                    emit(store, "critical", "unprotected_position",
                         "active position has no verified native stop",
                         {"execution_id": active["id"], "quantity": str(size),
                          "action": action["state"]})
                    return {"ok": False, "reason": "unprotected_position",
                            "active": active["id"], "halted": True,
                            "action": action["state"]}
        if active and active.get("mode") != config["mode"]:
            emit(store, "critical", "mode_mismatch", "execution mode differs from policy")
            engine.halt("execution mode differs from policy")
            return {"ok": False, "reason": "mode_mismatch"}
        if heartbeat_failure:
            return heartbeat_failure
        return {"ok": True, "heartbeat_age": heartbeat_age,
                "active": active["id"] if active else None, "protection": protection,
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
