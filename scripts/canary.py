#!/usr/bin/env python3
"""Deterministic shadow-position runner for registered canary strategies."""
from __future__ import annotations

import argparse
import uuid

from common import ROOT, Store, canonical, digest, load_config, save_json, timestamp, utcnow
from replay import (_advance_simulation, _candidate, _new_simulation,
                    _simulation_result)
from strategy_registry import list_strategies, strategy_identity, strategy_key


def _rank(strength):
    return {"none": 0, "weak": 1, "medium": 2, "strong": 3}.get(strength, 0)


def _best_candidate(snapshot, strategy):
    candidates = []
    for direction in ("long", "short"):
        for condition in "ABC":
            candidate = _candidate(snapshot, direction, condition, strategy["strategy_id"],
                                   strategy["version"], strategy["feature_version"],
                                   strategy_identity(strategy))
            if candidate and _rank(candidate["signal_strength"]) >= 2:
                candidates.append(candidate)
    return max(candidates, key=lambda item: (_rank(item["signal_strength"]), item["condition"])) if candidates else None


def _close_position(store, position, simulation, config):
    candidate = position["candidate"]
    result = _simulation_result(candidate, simulation, config)
    result.update({"schema_version": 2, "canary_id": position["canary_id"],
                   "strategy_id": position["strategy_id"], "strategy_version": position["strategy_version"],
                   "strategy_hash": candidate["strategy_hash"], "snapshot_id": candidate["snapshot_id"],
                   "symbol": candidate["symbol"], "direction": candidate["direction"],
                   "condition": candidate["condition"], "entry_price": candidate["entry"],
                   "closed_at": utcnow(), "source": "live_snapshot_canary"})
    store.put("canary_result", position["canary_id"], result, immutable=True)
    store.event("canary_closed", {"canary_id": position["canary_id"], "reason": result["exit_reason"],
                                   "strategy_id": position["strategy_id"], "strategy_version": position["strategy_version"]})


def tick(store, config, max_snapshots=1000):
    snapshots = sorted(store.all("snapshot"), key=lambda item: timestamp(item["created_at"]))[-max_snapshots:]
    registered = [row for row in list_strategies(store) if row["status"] == "canary"]
    strategies = [row for row in registered
                  if row["feature_version"] == config.get("feature_version")
                  and row["policy_hash"] == digest(config)]
    rejected_strategies = len(registered) - len(strategies)
    for strategy in registered:
        if strategy not in strategies:
            store.event("canary_skip", {"strategy_id": strategy["strategy_id"],
                                         "version": strategy["version"],
                                         "reason": "registered_identity_mismatch"})
    processed = opened = closed = 0
    for strategy in strategies:
        skey = strategy_key(strategy["strategy_id"], strategy["version"])
        for symbol in sorted({item["symbol"] for item in snapshots}):
            cursor_key = f"{skey}:{symbol}:cursor"
            cursor = store.get("canary_cursor", cursor_key) or {"created_at": "1970-01-01T00:00:00+00:00"}
            for item in (row for row in snapshots if row["symbol"] == symbol):
                if timestamp(item["created_at"]) <= timestamp(cursor["created_at"]):
                    continue
                pkey = f"{skey}:{symbol}"
                position = store.get("canary_position", pkey)
                if position and position.get("state") == "open":
                    candidate = position["candidate"]
                    simulation = position.get("simulation") or _new_simulation(candidate)
                    previous_exits = len(simulation["exits"])
                    _advance_simulation(candidate, simulation, item, config)
                    if simulation["closed"]:
                        _close_position(store, position, simulation, config)
                        store.put("canary_position", pkey, {**position, "simulation": simulation,
                                                            "state": "closed", "closed_at": utcnow()})
                        closed += 1
                    else:
                        if len(simulation["exits"]) > previous_exits:
                            store.event("canary_reduced", {"canary_id": position["canary_id"],
                                                           "exit": simulation["exits"][-1]})
                        store.put("canary_position", pkey, {**position, "simulation": simulation,
                                                            "last_price": float(item["price"]),
                                                            "last_snapshot_id": item["snapshot_id"]})
                elif item["features"].get("atr", 0) > item["features"].get("atr_p95", float("inf")):
                    store.event("canary_skip", {"strategy_id": strategy["strategy_id"], "version": strategy["version"],
                                                 "symbol": symbol, "reason": "market_too_volatile"})
                else:
                    candidate = _best_candidate(item, strategy)
                    open_count = len([row for row in store.all("canary_position")
                                      if row.get("strategy_id") == strategy["strategy_id"]
                                      and row.get("strategy_version") == strategy["version"]
                                      and row.get("state") == "open"])
                    if candidate and open_count < config.get("canary_max_open_positions", 1):
                        position = {"schema_version": 2, "canary_id": uuid.uuid4().hex,
                                    "strategy_id": strategy["strategy_id"], "strategy_version": strategy["version"],
                                    "symbol": symbol, "candidate": candidate, "opened_at": item["created_at"],
                                    "last_price": item["price"], "last_snapshot_id": item["snapshot_id"],
                                    "simulation": _new_simulation(candidate), "state": "open"}
                        store.put("canary_position", pkey, position)
                        store.event("canary_opened", {"canary_id": position["canary_id"], "strategy_id": strategy["strategy_id"],
                                                       "version": strategy["version"], "symbol": symbol,
                                                       "direction": candidate["direction"], "condition": candidate["condition"],
                                                       "entry": candidate["entry"]})
                        opened += 1
                cursor = {"created_at": item["created_at"], "snapshot_id": item["snapshot_id"]}
                processed += 1
            if cursor["created_at"] != "1970-01-01T00:00:00+00:00":
                store.put("canary_cursor", cursor_key, cursor)
    return {"strategies": len(strategies), "rejected_strategies": rejected_strategies,
            "snapshots_processed": processed,
            "opened": opened, "closed": closed, "open_positions": len([p for p in store.all("canary_position") if p.get("state") == "open"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["tick", "status"])
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "canary-latest.json"))
    args = parser.parse_args()
    config = load_config()
    store = Store(ROOT)
    try:
        if args.command == "tick":
            result = tick(store, config)
            save_json(args.output, {"schema_version": 2, "generated_at": utcnow(), **result,
                                    "policy_change_required": True})
        else:
            result = {"strategies": [row for row in list_strategies(store) if row["status"] == "canary"],
                      "positions": [row for row in store.all("canary_position") if row.get("state") == "open"],
                      "results": store.all("canary_result")}
        print(canonical(result))
    finally:
        store.close()
