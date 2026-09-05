#!/usr/bin/env python3
"""Offline walk-forward replay for challenger strategies; never calls private APIs."""
from __future__ import annotations

import argparse
import hashlib
import math
import time
from collections import defaultdict

from common import ROOT, Store, canonical, digest, save_json, timestamp, utcnow
from market import signal


def _strategy_hash(strategy_version, feature_version):
    return hashlib.sha256((strategy_version + ":" + feature_version).encode()).hexdigest()


def _candidate(snapshot, direction, condition, strategy_id, strategy_version, feature_version):
    evidence = signal(snapshot, direction, condition)
    if evidence["strength"] in ("none", "weak"):
        return None
    entry = float(snapshot["price"])
    atr = float(snapshot["features"]["atr"])
    if not math.isfinite(entry) or not math.isfinite(atr) or atr <= 0:
        return None
    risk = atr * 1.5
    stop = entry - risk if direction == "long" else entry + risk
    tp1 = entry + risk * 2.5 if direction == "long" else entry - risk * 2.5
    tp2 = entry + risk * 3.5 if direction == "long" else entry - risk * 3.5
    return {"symbol": snapshot["symbol"], "direction": direction, "condition": condition,
            "signal_strength": evidence["strength"], "entry": entry, "stop": stop,
            "tp1": tp1, "tp2": tp2, "created_at": snapshot["created_at"],
            "snapshot_id": snapshot["snapshot_id"], "strategy_id": strategy_id, "strategy_version": strategy_version,
            "feature_version": feature_version, "strategy_hash": _strategy_hash(strategy_version, feature_version)}


def _simulate(candidate, future, fee_fraction=0.0012):
    sign = 1 if candidate["direction"] == "long" else -1
    entry, stop, tp1 = candidate["entry"], candidate["stop"], candidate["tp1"]
    exit_price, reason = None, "horizon"
    for point in future:
        price = float(point["price"])
        if sign < 0 and price >= stop or sign > 0 and price <= stop:
            exit_price, reason = stop, "sl"
            break
        if sign > 0 and price >= tp1 or sign < 0 and price <= tp1:
            exit_price, reason = tp1, "tp1"
            break
    if exit_price is None:
        exit_price = float(future[-1]["price"]) if future else entry
    gross = sign * (exit_price - entry)
    costs = (entry + exit_price) * fee_fraction
    return {"net_pnl": gross - costs, "gross_pnl": gross, "costs": costs,
            "exit_reason": reason, "exit_price": exit_price,
            "horizon_points": len(future)}


def replay(store, strategy_id="baseline", strategy_version="challenger-1", feature_version="market-2", horizon=16):
    snapshots = sorted(store.all("snapshot"), key=lambda item: timestamp(item["created_at"]))
    by_symbol = defaultdict(list)
    for item in snapshots:
        by_symbol[item["symbol"]].append(item)
    results = []
    for symbol, items in by_symbol.items():
        for index, current in enumerate(items):
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    candidate = _candidate(current, direction, condition, strategy_id, strategy_version, feature_version)
                    if not candidate:
                        continue
                    result = _simulate(candidate, future)
                    record = {"schema_version": 2, "shadow_id": digest({"snapshot_id": candidate["snapshot_id"], "direction": direction, "condition": condition, "strategy_hash": candidate["strategy_hash"]})[:32],
                              **candidate, **result, "generated_at": utcnow(), "source": "offline_replay"}
                    if not store.get("shadow_result", record["shadow_id"]):
                        store.put("shadow_result", record["shadow_id"], record, immutable=True)
                    results.append(record)
    store.event("replay", {"strategy_version": strategy_version, "feature_version": feature_version,
                            "snapshots": len(snapshots), "shadow_results": len(results)})
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy-id", default="baseline")
    parser.add_argument("--strategy-version", default="challenger-1")
    parser.add_argument("--feature-version", default="market-2")
    parser.add_argument("--horizon", type=int, default=16)
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "replay-latest.json"))
    args = parser.parse_args()
    if args.horizon < 1 or args.horizon > 168:
        raise SystemExit("horizon must be between 1 and 168")
    store = Store(ROOT)
    try:
        results = replay(store, args.strategy_id, args.strategy_version, args.feature_version, args.horizon)
        report = {"schema_version": 2, "generated_at": utcnow(), "strategy_id": args.strategy_id, "strategy_version": args.strategy_version,
                  "feature_version": args.feature_version, "shadow_trades": len(results),
                  "policy_change_required": True,
                  "disclaimer": "Offline replay only; no orders, live state or policy are changed."}
        save_json(args.output, report)
        print(canonical(report))
    finally:
        store.close()
