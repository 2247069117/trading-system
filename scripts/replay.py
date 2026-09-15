#!/usr/bin/env python3
"""Offline walk-forward replay for challenger strategies; never calls private APIs."""
from __future__ import annotations

import argparse
import math
from collections import defaultdict

from common import ROOT, Store, canonical, digest, load_config, save_json, timestamp, utcnow
from market import signal
from risk_gate import estimated_trade_cost
from strategy_registry import EVIDENCE_MODEL_VERSION, strategy_identity, strategy_key


def _candidate(snapshot, direction, condition, strategy_id, strategy_version,
               feature_version, strategy_hash):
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
            "feature_version": feature_version, "strategy_hash": strategy_hash,
            "simulation_version": EVIDENCE_MODEL_VERSION}


def _simulation_config(config=None):
    return {"taker_fee_pct": .0006, "funding_reserve_pct": .002,
            "slippage_pct": .002, "reduce_at_hours": 24,
            "close_at_hours": 48, "emergency_move_pct": .03,
            # Profit ratchet (r20's three-stage ladder), OFF by default so every
            # existing challenger/evidence path is byte-identical until a
            # configuration explicitly enables it.
            "profit_ratchet": False,
            "ratchet_breakeven_r": 0.8,   # stage 1 trigger, in multiples of R
            "ratchet_lock_r": 1.5,        # stage 2 trigger
            "ratchet_lock_profit_r": 0.6, # stage 2 parks the stop here
            "ratchet_buffer_pct": 0.002,  # stage 1 = entry + 0.20% (cost side)
            **(config or {})}


def _ratchet_stop(candidate, state, config):
    """Where the stop would sit after applying the ratchet to a favorable peak.

    Only ever tightens toward profit, never widens: a long's stop only moves up.
    The result takes effect from the NEXT observation, never inside the bar that
    triggered it — a 1h bar exposes only high/low/close, so any claim that the
    trade was protected within the same bar it peaked would be inventing the
    intra-bar path. This keeps every measured ratchet benefit to bars where the
    protection was already in place when price came back.
    """
    sign = 1 if candidate["direction"] == "long" else -1
    entry, base = float(candidate["entry"]), float(candidate["stop"])
    risk = abs(entry - base)
    if risk <= 0:
        return state["stop"], state["ratchet_stage"]
    peak = float(state.get("peak") or 0.0)
    peak_r = sign * (peak - entry) / risk if peak else 0.0
    stop, stage = state["stop"], state["ratchet_stage"]
    if peak_r >= config["ratchet_lock_r"] and stage < 2:
        stop, stage = entry + sign * risk * config["ratchet_lock_profit_r"], 2
    elif peak_r >= config["ratchet_breakeven_r"] and stage < 1:
        offset = max(0.0, entry * config["ratchet_buffer_pct"])
        stop, stage = entry + sign * offset, 1
    # Monotone: never move the stop away from price, whatever the arithmetic said.
    if sign > 0:
        stop = max(stop, state["stop"])
    else:
        stop = min(stop, state["stop"])
    return stop, max(stage, state["ratchet_stage"])


def _new_simulation(candidate):
    opened_at = timestamp(candidate["created_at"])
    return {"remaining": 1.0, "tp1_done": False, "time_reduced": False,
            "exits": [], "samples": [], "opened_at": opened_at,
            "last_observation_at": opened_at, "last_candle_close_at": opened_at,
            "closed": False,
            # ratchet state: the live stop level, the ladder stage, and the
            # running favorable peak used to decide raises
            "stop": float(candidate["stop"]), "ratchet_stage": 0, "peak": None}


def _observations(point, state):
    point_at = timestamp(point["created_at"]) if point.get("created_at") else state["last_observation_at"] + 1
    observations = []
    for row in point.get("candles_1h", []):
        open_at = int(row[0]) / 1000
        close_at = open_at + 3600
        # Exclude the entry candle because part of its high/low predates entry.
        if (open_at >= state["opened_at"]
                and state["last_candle_close_at"] < close_at <= point_at):
            observations.append({"at": close_at, "high": float(row[2]),
                                 "low": float(row[3]), "price": float(row[4]),
                                 "source": "1h_candle"})
    if observations:
        state["last_candle_close_at"] = max(item["at"] for item in observations)
    if point_at > state["last_observation_at"]:
        price = float(point["price"])
        observations.append({"at": point_at, "high": price, "low": price,
                             "price": price, "source": "snapshot"})
    state["last_observation_at"] = max(state["last_observation_at"], point_at)
    return sorted(observations, key=lambda item: (item["at"], item["source"] == "snapshot"))


def _add_exit(state, quantity, price, reason, at):
    quantity = min(state["remaining"], quantity)
    if quantity <= 0:
        return
    state["exits"].append({"quantity": quantity, "price": float(price),
                           "reason": reason, "at": at})
    state["remaining"] -= quantity
    if state["remaining"] <= 1e-12:
        state["remaining"] = 0.0
        state["closed"] = True


def _advance_simulation(candidate, state, point, config=None):
    config = _simulation_config(config)
    sign = 1 if candidate["direction"] == "long" else -1
    entry = float(candidate["entry"])
    tp1, tp2 = float(candidate["tp1"]), float(candidate["tp2"])
    ratchet = bool(config["profit_ratchet"])
    for observation in _observations(point, state):
        if state["closed"]:
            break
        held = observation["at"] - state["opened_at"]
        price, high, low = observation["price"], observation["high"], observation["low"]
        samples = [sample for sample in state["samples"] if observation["at"] - sample[0] <= 60]
        emergency = any(sign * (price - sample[1]) / sample[1]
                        <= -config["emergency_move_pct"] for sample in samples)
        state["samples"] = samples + [[observation["at"], price]]
        if ratchet:
            # Raise from PRIOR bars' peak only, then fold this bar's extreme in for
            # the next one. This bar's own high never protects this bar's pullback.
            state["stop"], state["ratchet_stage"] = _ratchet_stop(candidate, state, config)
            state["peak"] = (max(state["peak"] or high, high) if sign > 0
                             else min(state["peak"] or low, low))
        stop = state["stop"] if ratchet else float(candidate["stop"])
        hit_stop = low <= stop if sign > 0 else high >= stop
        if hit_stop or emergency:
            reason = "stop_loss"
            if hit_stop and ratchet and state["ratchet_stage"] == 1:
                reason = "ratchet_breakeven"
            elif hit_stop and ratchet and state["ratchet_stage"] >= 2:
                reason = "ratchet_lock"
            _add_exit(state, state["remaining"], stop if hit_stop else price,
                      reason if hit_stop else "emergency", observation["at"])
            continue
        if held >= config["close_at_hours"] * 3600:
            _add_exit(state, state["remaining"], price, "time_close", observation["at"])
            continue
        hit_tp2 = high >= tp2 if sign > 0 else low <= tp2
        if hit_tp2:
            if not state["tp1_done"]:
                _add_exit(state, max(0.0, state["remaining"] - .5), tp1,
                          "tp1", observation["at"])
                state["tp1_done"] = True
            _add_exit(state, state["remaining"], tp2, "tp2", observation["at"])
            continue
        hit_tp1 = high >= tp1 if sign > 0 else low <= tp1
        if hit_tp1 and not state["tp1_done"]:
            _add_exit(state, max(0.0, state["remaining"] - .5), tp1,
                      "tp1", observation["at"])
            state["tp1_done"] = True
        elif (not state["tp1_done"] and not state["time_reduced"]
              and held >= config["reduce_at_hours"] * 3600):
            _add_exit(state, max(0.0, state["remaining"] - .5), price,
                      "time_reduce", observation["at"])
            state["time_reduced"] = True
    return state


def _simulation_result(candidate, state, config=None, horizon_points=0):
    config = _simulation_config(config)
    entry = float(candidate["entry"])
    sign = 1 if candidate["direction"] == "long" else -1
    gross = sum(sign * (leg["price"] - entry) * leg["quantity"] for leg in state["exits"])
    exit_notional = sum(leg["price"] * leg["quantity"] for leg in state["exits"])
    costs = estimated_trade_cost(entry, exit_notional, config)
    last = state["exits"][-1]
    return {"net_pnl": gross - costs, "gross_pnl": gross, "costs": costs,
            "exit_reason": last["reason"], "exit_price": last["price"],
            "exit_legs": list(state["exits"]), "horizon_points": horizon_points}


def _simulate(candidate, future, config=None):
    state = _new_simulation(candidate)
    for point in future:
        _advance_simulation(candidate, state, point, config)
        if state["closed"]:
            break
    if not state["closed"]:
        price = float(future[-1]["price"]) if future else float(candidate["entry"])
        _add_exit(state, state["remaining"], price, "horizon", state["last_observation_at"])
    return _simulation_result(candidate, state, config, len(future))


def replay(store, strategy_id="baseline", strategy_version="challenger-1",
           feature_version="market-2", horizon=16, config=None):
    if config is None:
        raise ValueError("replay requires the registered strategy policy configuration")
    strategy = store.get("strategy", strategy_key(strategy_id, strategy_version))
    if not strategy:
        raise ValueError("replay strategy version is not registered")
    if strategy["feature_version"] != feature_version:
        raise ValueError("replay feature version does not match registered strategy")
    if strategy["policy_hash"] != digest(config):
        raise ValueError("replay configuration does not match registered strategy policy")
    strategy_hash = strategy_identity(strategy)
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
                    candidate = _candidate(current, direction, condition, strategy_id,
                                           strategy_version, feature_version, strategy_hash)
                    if not candidate:
                        continue
                    result = _simulate(candidate, future, config)
                    record = {"schema_version": 2, "shadow_id": digest({"snapshot_id": candidate["snapshot_id"], "direction": direction, "condition": condition, "strategy_hash": candidate["strategy_hash"], "simulation_version": EVIDENCE_MODEL_VERSION})[:32],
                              **candidate, **result, "generated_at": utcnow(), "source": "offline_replay"}
                    if not store.get("shadow_result", record["shadow_id"]):
                        store.put("shadow_result", record["shadow_id"], record, immutable=True)
                    results.append(record)
    store.event("replay", {"strategy_id": strategy_id, "strategy_version": strategy_version,
                            "strategy_hash": strategy_hash,
                            "simulation_version": EVIDENCE_MODEL_VERSION,
                            "feature_version": feature_version,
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
        results = replay(store, args.strategy_id, args.strategy_version, args.feature_version,
                         args.horizon, load_config())
        report = {"schema_version": 2, "generated_at": utcnow(), "strategy_id": args.strategy_id, "strategy_version": args.strategy_version,
                  "feature_version": args.feature_version,
                  "strategy_hash": strategy_identity(store.get("strategy", strategy_key(args.strategy_id, args.strategy_version))),
                  "simulation_version": EVIDENCE_MODEL_VERSION,
                  "shadow_trades": len(results),
                  "policy_change_required": True,
                  "disclaimer": "Offline replay only; no orders, live state or policy are changed."}
        save_json(args.output, report)
        print(canonical(report))
    finally:
        store.close()
