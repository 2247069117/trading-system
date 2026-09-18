#!/usr/bin/env python3
"""Offline walk-forward replay for challenger strategies; never calls private APIs."""
from __future__ import annotations

import argparse
import math
from collections import defaultdict

import ratchet
from common import (ROOT, Store, canonical, derived_levels, digest, load_config,
                    save_json, stop_atr_mult, timestamp, tp_r_mults, utcnow)
from market import signal
from regime import history as regime_history, policy as regime_policy, view_at as regime_view_at
from risk_gate import estimated_trade_cost, rr_threshold
from schema import calculate_rr
from strategy_registry import EVIDENCE_MODEL_VERSION, strategy_identity, strategy_key


SNAPSHOT_SECONDS = 900  # the observed scan cadence: one snapshot per 15 minutes

# Exit geometry, in units of ATR and of R. These were literals inside `_candidate`
# (risk=1.5*ATR, tp1=2.5R, tp2=3.5R) while `strategist.TUNABLE` exposed `rr_min_*`,
# `risk_cap_*` and the holding clocks. The result was a rig that could not SEE the
# knobs it was scoring: changing `rr_min_medium` 2.5 -> 1.5 left all 2053 shadow
# results byte-identical, so every candidate scored exactly like the incumbent and the
# promotion gate could never open - for ANY candidate, however sound.
#
# The derivation itself now lives in `common.derived_levels` and the LIVE gate calls the
# same function (route B). That matters more than where the numbers sit: while these were
# policy but read only here, a candidate could change `tp1_r_mult` and move the RIG while
# live take-profits still came from whatever the proposer wrote - the reviewer rejected
# baseline-14 for exactly that ("只改了模拟器常量"). One function, both sides, or the
# evidence describes a system that does not exist.
DEFAULT_GEOMETRY = {"stop_atr_mult": 1.5, "tp1_r_mult": 2.5, "tp2_r_mult": 3.5}


def geometry(config):
    """The multiples the rig simulates, through the shared accessors.

    Kept as a named function because callers and tests read it, but it is now a thin
    view over `common.stop_atr_mult` / `common.tp_r_mults` so the defaults cannot drift
    between this file and the gate.
    """
    tp1, tp2 = tp_r_mults(config)
    return {"stop_atr_mult": stop_atr_mult(config), "tp1_r_mult": tp1, "tp2_r_mult": tp2}


def _passes_entry_standard(candidate, config):
    """Replay the LIVE entry standard, not just the signal template.

    `_candidate` builds a mechanical trade from a signal; the live gate then refuses it
    for reasons that are pure arithmetic (`rr_too_low`, `sl_too_tight`, `sl_inside_atr`)
    and knowable at this point. Simulating trades the gate would have refused is how a
    rig reports an `edge` that the live system can never harvest - measured 2026-09-14:
    the mechanical arm showed gross +0.0498R while no such proposal could clear the
    gate, and the 84 live proposals clustered at tp1_r p50=3.71 precisely BECAUSE the
    2.5R standard rejected the rest. Only the arithmetic checks are replayed here: the
    snapshot/regime freshness checks depend on runtime state, not on strategy, and
    including them would make evidence a function of the clock.
    """
    if config is None:
        return True
    cost = (2 * config.get("taker_fee_pct", .0005) + config.get("expected_slippage_pct", .0005)
            + config.get("expected_funding_pct", .0003))
    proposal = {"entry_price": candidate["entry"], "stop_loss": candidate["stop"],
                "tp1": candidate["tp1"], "tp2": candidate["tp2"],
                "direction": candidate["direction"],
                "signal_strength": candidate["signal_strength"]}
    if calculate_rr(proposal, None, cost) < rr_threshold(config, candidate["signal_strength"]):
        return False
    entry, stop = float(candidate["entry"]), float(candidate["stop"])
    if entry <= 0:
        return False
    friction_budget = config.get("max_friction_r", 0.10)
    if friction_budget > 0 and abs(entry - stop) / entry < cost / friction_budget:
        return False
    return True


def _candidate(snapshot, direction, condition, strategy_id, strategy_version,
               feature_version, strategy_hash, config=None):
    evidence = signal(snapshot, direction, condition)
    if evidence["strength"] in ("none", "weak"):
        return None
    entry = float(snapshot["price"])
    atr = float(snapshot["features"]["atr"])
    if not math.isfinite(entry) or not math.isfinite(atr) or atr <= 0:
        return None
    levels = derived_levels(entry, atr, direction, config)
    stop, tp1, tp2 = levels["stop_loss"], levels["tp1"], levels["tp2"]
    value = {"symbol": snapshot["symbol"], "direction": direction, "condition": condition,
             "signal_strength": evidence["strength"], "entry": entry, "stop": stop,
             "tp1": tp1, "tp2": tp2, "created_at": snapshot["created_at"],
             "snapshot_id": snapshot["snapshot_id"], "strategy_id": strategy_id, "strategy_version": strategy_version,
             "feature_version": feature_version, "strategy_hash": strategy_hash,
             "simulation_version": EVIDENCE_MODEL_VERSION}
    if not _passes_entry_standard(value, config):
        return None
    return value


def policy_horizon(config):
    """How many snapshots a trade must be allowed to live, derived from policy.

    `horizon=16` was hardcoded, and at the 900s scan cadence that is 4.0 HOURS, while the
    policy holds for `close_at_hours=48` and the five settled live trades really ran 0.3h
    to 48.0h (median ~17h). So the rig closed most trades on a truncation the live system
    never applies, and reported the truncation as the strategy's outcome: at 16 points 79%
    of exits were `horizon`, gross +0.0162R; at the policy horizon only 22% are `horizon`
    and gross is -0.1725R. The truncation was FLATTERING the strategy, which means every
    replay-derived verdict about edge was a verdict about a 4-hour strategy.

    Derived rather than written down, so a change to `close_at_hours` moves the window with
    it. One extra point of slack so the final bar can still register the time close.
    """
    hours = float(config.get("close_at_hours", 48))
    return max(2, int(math.ceil(hours * 3600 / SNAPSHOT_SECONDS)) + 2)


def _simulation_config(config=None):
    return {"taker_fee_pct": .0005, "expected_slippage_pct": .0005,
            "expected_funding_pct": .0003, "reduce_at_hours": 24,
            "close_at_hours": 48, "emergency_move_pct": .03,
            # Profit ratchet thresholds: the arithmetic lives in ratchet.py so the
            # rig has exactly one implementation of it.
            # `profit_ratchet` OFF by default keeps every existing challenger and
            # evidence path byte-identical until a configuration enables it.
            "profit_ratchet": False,
            **(config or {})}


def _ratchet_stop(candidate, state, config):
    """Where the stop would sit after applying the shared ladder to a stored peak.

    The arithmetic is delegated to `ratchet.py` (the shared module), and this
    function only adds the once-per-tick monotonicity bookkeeping.
    The caller must have folded only PRIOR observations into `state["peak"]`; see
    the module docstring for why that is what keeps the measurement honest.
    """
    direction = candidate["direction"]
    entry, base = float(candidate["entry"]), float(candidate["stop"])
    risk = abs(entry - base)
    if risk <= 0:
        return state["stop"], state["ratchet_stage"]
    peak = float(state.get("peak") or 0.0)
    peak_r = (1 if direction == "long" else -1) * (peak - entry) / risk if peak else 0.0
    locked = ratchet.locked_level(direction, entry, risk, peak_r, config)
    stop = ratchet.effective_stop(direction, state["stop"], locked)
    # `effective_stop` already refuses to loosen; the max/min below is the belt to
    # that suspenders so no arithmetic surprise can ever widen the live risk.
    stop = max(stop, state["stop"]) if direction == "long" else min(stop, state["stop"])
    stage = max(ratchet.stage_for(peak_r, config), state["ratchet_stage"])
    return stop, stage


def _new_simulation(candidate):
    opened_at = timestamp(candidate["created_at"])
    # `remaining` is a FRACTION of one position, not a coin count: 1.0 means "the whole
    # position", and the partial exits below take half of it. The size is deliberately not
    # a coin count - see `_simulation_result` for why reporting a per-symbol coin count
    # made the gate's cross-symbol statistics meaningless.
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
    # Named `ladder_on` rather than `ratchet`: a local called `ratchet` would shadow
    # the imported module inside this function, so any later `ratchet.` call here
    # would fail with a bewildering "bool has no attribute" error.
    ladder_on = bool(config["profit_ratchet"])
    for observation in _observations(point, state):
        if state["closed"]:
            break
        held = observation["at"] - state["opened_at"]
        price, high, low = observation["price"], observation["high"], observation["low"]
        samples = [sample for sample in state["samples"] if observation["at"] - sample[0] <= 60]
        emergency = any(sign * (price - sample[1]) / sample[1]
                        <= -config["emergency_move_pct"] for sample in samples)
        state["samples"] = samples + [[observation["at"], price]]
        if ladder_on:
            # Raise from PRIOR bars' peak only, then fold this bar's extreme in for
            # the next one. This bar's own high never protects this bar's pullback.
            state["stop"], state["ratchet_stage"] = _ratchet_stop(candidate, state, config)
            state["peak"] = (max(state["peak"] or high, high) if sign > 0
                             else min(state["peak"] or low, low))
        stop = state["stop"] if ladder_on else float(candidate["stop"])
        hit_stop = low <= stop if sign > 0 else high >= stop
        if hit_stop or emergency:
            reason = "stop_loss"
            if hit_stop and ladder_on and state["ratchet_stage"] == 1:
                reason = "ratchet_breakeven"
            elif hit_stop and ladder_on and state["ratchet_stage"] >= 2:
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
    """One simulated trade's outcome, expressed in R.

    The unit is load-bearing because `strategy_registry.score()` aggregates these records
    ACROSS symbols into one profit factor, one net PnL and one drawdown ratio. The raw
    arithmetic here returns a PRICE MOVE (a fraction of a position times a price change),
    so with one unit of ETH against one unit of XRP the two notionals differ by ~1900x and
    the aggregate mostly answers "did the most expensive symbol do well". Measured on
    baseline-13's 634 records: ETH supplied 94.9% of gross profit and XRP 0.1%, from the
    same nominal position size, and the gate's four statistics were read off that sum.

    Live sizes from a fixed RISK budget (`risk_gate.size_order` divides the budget by the
    per-coin stop distance), so the rig divides by the R distance instead: every trade is
    reported as a multiple of what it risked. R is comparable across symbols and is the
    unit the rest of the policy already reasons in (`rr_min`, `tp1_r_mult`, `max_friction_r`).
    Costs scale with the position, so dividing them by the same distance keeps
    `net = gross - costs` exact; at a friction-floor stop they come to ~0.10R, which is
    exactly `max_friction_r`.
    """
    config = _simulation_config(config)
    entry = float(candidate["entry"])
    risk = abs(entry - float(candidate["stop"]))
    if not math.isfinite(risk) or risk <= 0:
        raise ValueError("candidate has no risk distance to normalise the result by")
    sign = 1 if candidate["direction"] == "long" else -1
    gross = sum(sign * (leg["price"] - entry) * leg["quantity"] for leg in state["exits"])
    exit_notional = sum(leg["price"] * leg["quantity"] for leg in state["exits"])
    costs = estimated_trade_cost(entry, exit_notional, config)
    last = state["exits"][-1]
    return {"net_pnl": (gross - costs) / risk, "gross_pnl": gross / risk,
            "costs": costs / risk, "risk_distance": risk, "unit": "R",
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


def _gate_at(regime_records, moment, disabled):
    """`(skip, barred)` for one snapshot: the gate's own view plus the candidate's bar.

    `skip` is True for a snapshot predating the deployment's first sealed regime record.
    Such a snapshot has no knowable gate state (`gate_view` reports `missing`), and scoring
    it would put trades whose gate outcome cannot be determined into the evidence that
    decides a promotion. Measured: 623 of 4621 stored snapshots predate 2026-09-09T13:30,
    the first record.

    A deployment with NO regime records at all is ungated rather than skipped: the gate is
    then not part of this deployment's behaviour, so there is nothing to model, and skipping
    would silently mint ZERO evidence for every candidate - the "healthy but never promotes"
    failure shape this loop keeps producing.

    A stale/disabled reading yields an empty bar, because `gate_view` degrades it to neutral
    and the live gate therefore refuses nothing.
    """
    if not regime_records:
        return False, []
    view = regime_view_at(regime_records, moment)
    if view["state"] == "missing":
        return True, []
    if view["state"] != "assessed":
        return False, []
    return False, list(disabled.get(view.get("label")) or [])


def replay(store, strategy_id="baseline", strategy_version="challenger-1",
           feature_version="market-2", horizon=None, config=None):
    if config is None:
        raise ValueError("replay requires the registered strategy policy configuration")
    if horizon is None:
        horizon = policy_horizon(config)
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
    # Apply the regime gate the way the live `risk_gate` does, because a rig that scores
    # trades the gate would refuse reports an edge nobody can harvest. Two things follow:
    #
    #   * a candidate that disables a template (`disabled_conditions`) must produce
    #     DIFFERENT evidence from the incumbent, or the change is unverifiable - the same
    #     failure as model 4's hardcoded geometry, where lowering `rr_min` left all 2053
    #     records byte-identical;
    #   * the gate's own `gate_view` decides which templates are barred, so freshness, TTL
    #     and the neutral fallback are the gate's rules rather than a second implementation
    #     of them (a re-implemented labeler already produced one wrong measurement here).
    #
    # Snapshots predating the first sealed regime record have no knowable gate state. They
    # are SKIPPED rather than scored as ungated: `gate_view` returns neutral there, but that
    # neutral is an artifact of the record not existing yet, not a reading the gate took.
    # Scoring them would mix trades whose gate outcome is unknowable into evidence that
    # decides a promotion. Measured: 623 of 4621 snapshots predate the first regime record
    # (2026-09-09T13:30); every later snapshot has a fresh label (stale = 0).
    regime_records = regime_history(store)
    # The CANDIDATE's policy names the bar; the gate's own view decides whether the reading
    # was fresh enough to apply it. Reading the bar from the incumbent's policy instead
    # would make a proposal to disable a template produce byte-identical evidence - the
    # unverifiable-change failure this whole path exists to remove.
    disabled = (regime_policy(config).get("disabled_conditions") or {})
    gated_out = skipped_ungated = 0
    results = []
    for symbol, items in by_symbol.items():
        for index, current in enumerate(items):
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            skip, barred = _gate_at(regime_records, timestamp(current["created_at"]), disabled)
            if skip:
                skipped_ungated += 1
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    if condition in barred:
                        gated_out += 1
                        continue
                    candidate = _candidate(current, direction, condition, strategy_id,
                                           strategy_version, feature_version, strategy_hash,
                                           config)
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
                            "snapshots": len(snapshots), "shadow_results": len(results),
                            "gated_out": gated_out,
                            "snapshots_without_regime_label": skipped_ungated,
                            "disabled_conditions": disabled})
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy-id", default="baseline")
    parser.add_argument("--strategy-version", default="challenger-1")
    parser.add_argument("--feature-version", default="market-2")
    parser.add_argument("--horizon", type=int, default=None,
                        help="lookahead in snapshots; default derives from "
                             "policy close_at_hours")
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "replay-latest.json"))
    args = parser.parse_args()
    if args.horizon is not None and not 1 <= args.horizon <= 672:
        raise SystemExit("horizon must be between 1 and 672 snapshots")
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
