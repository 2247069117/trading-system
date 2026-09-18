#!/usr/bin/env python3
"""Versioned strategy registry and deterministic challenger promotion gate."""
from __future__ import annotations

import argparse
import math
from pathlib import Path

from common import ROOT, Store, canonical, digest, load_config, save_json, utcnow

STATUSES = {"shadow", "canary", "active", "retired"}
EVIDENCE_MODEL_VERSION = "execution-model-7"
# 4: replay window follows policy holding period.
# 5: the rig stopped being blind to the knobs it scores. `_candidate` used to hardcode
#    risk=1.5*ATR / tp1=2.5R / tp2=3.5R and ignored `rr_min_*` entirely, so lowering
#    `rr_min_medium` 2.5 -> 1.5 left all 2053 shadow results byte-identical and every
#    candidate scored exactly like the incumbent. Under model 4 no candidate could ever
#    clear the gate; the version bump is what retires that poisoned evidence.
# 6: `_simulation_result` returned a PRICE MOVE (a fraction of a position times a price
#    change), and `score()` aggregates those across symbols into one profit factor, one
#    net PnL and one drawdown ratio. Because the rig's position was one unit of the
#    symbol, ETH (2600 U/unit) and XRP (1.36 U/unit) differed by ~1900x in notional, so
#    the aggregate mostly measured which symbol was expensive: on baseline-13's 634
#    records ETH supplied 94.9% of gross profit and XRP 0.1%. Live trades a fixed RISK
#    budget instead, so the rig now divides by the R distance and reports R - the unit
#    `rr_min`, `tp1_r_mult` and `max_friction_r` already use. The bump retires the
#    price-move evidence; a candidate scored on it was scored on the wrong quantity.
# 7: the rig applies the regime gate. Model 6 scored every candidate the gate would refuse,
#    so a candidate that barred a template (`disabled_conditions`) was scored on that
#    template's trades and produced evidence BYTE-IDENTICAL to the incumbent's - an
#    unverifiable change, the same shape as the model-4 defect. The bump retires that
#    evidence; `_strategy_evidence` filters on this stamp, so model 6 records are not read.
# The immutable identity of a strategy version. registered_at is metadata only.
IDENTITY_FIELDS = ("schema_version", "strategy_id", "version", "prompt_hash",
                   "feature_version", "policy_hash")


def strategy_key(strategy_id, version):
    return f"{strategy_id}:{version}"


def strategy_identity(strategy):
    """Content identity for evidence produced by one registered strategy."""
    return digest({field: strategy[field] for field in (
        "schema_version", "strategy_id", "version", "prompt_hash",
        "feature_version", "policy_hash",
    )})


def register(store, strategy_id, version, prompt_hash, feature_version, policy_hash, status="shadow"):
    if status not in STATUSES:
        raise ValueError("invalid strategy status")
    if not strategy_id or not version or len(prompt_hash) != 64 or len(policy_hash) != 64:
        raise ValueError("invalid strategy metadata")
    key = strategy_key(strategy_id, version)
    existing = store.get("strategy", key)
    value = {"schema_version": 2, "strategy_id": strategy_id, "version": version,
             "prompt_hash": prompt_hash, "feature_version": feature_version,
             "policy_hash": policy_hash, "registered_at": utcnow()}
    # `active` is an exclusive slot, not a badge for every version ever deployed. Promotion
    # checks "retire the current active before activating", so if a version bump merely
    # registered a new active without retiring its predecessor the slot would accumulate
    # claimants and NO strategy could ever be activated again. Observed live: eleven
    # versions all reported `active` since 2026-09-05, which silently blocked the whole
    # promotion path. Retire the predecessor here so the invariant holds by construction.
    if status == "active":
        for row in store.all("strategy"):
            if row.get("strategy_id") != strategy_id or row.get("version") == version:
                continue
            other = strategy_key(row["strategy_id"], row["version"])
            if (store.get("strategy_status", other) or {}).get("status") == "active":
                store.put("strategy_status", other,
                          {"status": "retired", "updated_at": utcnow(),
                           "operator": "superseded by " + version})
                store.event("strategy_retired", {"strategy_id": strategy_id,
                                                 "version": row["version"],
                                                 "operator": "superseded by " + version})
    if existing:
        # registered_at changes on each call and is not part of the immutable identity.
        if any(existing.get(field) != value[field] for field in IDENTITY_FIELDS):
            raise ValueError("strategy version is immutable")
        return {**existing, "status": current_status(store, key)}
    store.put("strategy", key, value, immutable=True)
    store.put("strategy_status", key, {"status": status, "updated_at": utcnow()}, immutable=True)
    store.event("strategy_registered", {**value, "status": status})
    return {**value, "status": current_status(store, key)}


def identity_drift(store, strategy_id, version, prompt_hash, feature_version, policy_hash):
    """Name every immutable field that differs from the registered record (#19).

    Returns None when the version is unregistered or the identity matches.
    """
    existing = store.get("strategy", strategy_key(strategy_id, version))
    if not existing:
        return None
    value = {"schema_version": 2, "strategy_id": strategy_id, "version": version,
             "prompt_hash": prompt_hash, "feature_version": feature_version,
             "policy_hash": policy_hash}
    changed = [field for field in IDENTITY_FIELDS if existing.get(field) != value[field]]
    if not changed:
        return None
    return {"strategy_id": strategy_id, "version": version, "changed": changed,
            "registered": {field: existing.get(field) for field in IDENTITY_FIELDS},
            "current": value}


def current_status(store, key):
    rows = [r for r in store.all("strategy_status") if r.get("key") == key]
    # Legacy records are keyed by the object id in Store, so status lookup is done
    # through the compact status payload as well as the key below.
    direct = store.get("strategy_status", key)
    return (direct or {}).get("status", "shadow")


def list_strategies(store):
    rows = []
    for strategy in store.all("strategy"):
        key = strategy_key(strategy["strategy_id"], strategy["version"])
        rows.append({**strategy, "status": current_status(store, key)})
    return sorted(rows, key=lambda row: (row["strategy_id"], row["version"]))


def _stats(items):
    """Aggregate replay outcomes. The unit is R (see `replay._simulation_result`).

    `net_pnl` is a multiple of what each trade risked, not a currency amount: live sizes
    from a fixed risk budget, so R is the only unit comparable across symbols and the only
    one whose sum means anything. A record carrying a different unit is rejected rather
    than silently added, because mixing them is exactly the defect that made ETH dominate
    the gate (94.9% of gross profit on one nominal position size).
    """
    for item in items:
        unit = item.get("unit")
        if unit is not None and unit != "R":
            raise ValueError("replay evidence is not in R: unit=%r" % unit)
    pnls = [float(item.get("net_pnl") or 0) for item in items]
    wins = [p for p in pnls if p > 0]
    losses = [abs(p) for p in pnls if p < 0]
    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    gross_profit, gross_loss = sum(wins), sum(losses)
    profit_factor = gross_profit/gross_loss if gross_loss else None
    return {"trades": len(pnls), "wins": len(wins), "win_rate": len(wins)/len(pnls) if pnls else 0.0,
            "net_pnl": sum(pnls), "expectancy": sum(pnls)/len(pnls) if pnls else 0.0,
            "profit_factor": profit_factor, "all_wins": bool(gross_profit and not gross_loss),
            "max_drawdown": max_drawdown,
            "drawdown_ratio": max_drawdown/max(1.0, gross_profit) if pnls else 0.0}


def _strategy_evidence(store, strategy_id, version, expected_hash):
    candidates = [item for item in store.all("shadow_result")
                  if item.get("strategy_id") == strategy_id
                  and item.get("strategy_version") == version]
    items = [item for item in candidates
             if item.get("strategy_hash") == expected_hash
             and item.get("simulation_version") == EVIDENCE_MODEL_VERSION]
    return sorted(items, key=lambda item: item.get("shadow_id", "")), len(candidates) - len(items)


def score(store, strategy_hash=None, strategy_id=None, version=None, min_samples=50,
          min_profit_factor=1.2, max_drawdown_ratio=0.50):
    if not strategy_id or not version:
        raise ValueError("score requires a registered strategy_id and version")
    strategy = store.get("strategy", strategy_key(strategy_id, version))
    if not strategy:
        raise ValueError("strategy version is not registered")
    expected_hash = strategy_identity(strategy)
    if strategy_hash and strategy_hash != expected_hash:
        raise ValueError("strategy hash does not match registered identity")
    items, rejected_results = _strategy_evidence(store, strategy_id, version, expected_hash)
    stats = _stats(items)
    pf_ok = ((stats["profit_factor"] is not None and stats["profit_factor"] >= min_profit_factor)
             or stats["all_wins"])
    gate = {"sample_size_ok": stats["trades"] >= min_samples,
            "profit_factor_ok": pf_ok, "net_pnl_ok": stats["net_pnl"] > 0,
            "drawdown_ok": stats["drawdown_ratio"] <= max_drawdown_ratio}
    report = {"schema_version": 2, "generated_at": utcnow(), "strategy_hash": expected_hash,
              "strategy_id": strategy_id, "version": version, "stats": stats, "gate": gate,
              "eligible": all(gate.values()), "rejected_results": rejected_results,
              "evidence_digest": digest(items),
              "policy_change_required": True,
              "disclaimer": "Advisory challenger score only; it cannot change live policy."}
    report["score_id"] = digest(report)
    store.put("strategy_score", report["score_id"], report, immutable=True)
    return report


def promote(store, strategy_id, version, target, score_report, operator):
    if target not in {"canary", "active"}:
        raise ValueError("target must be canary or active")
    if not operator or len(operator) < 3:
        raise ValueError("operator identity is required")
    key = strategy_key(strategy_id, version)
    strategy = store.get("strategy", key)
    if not strategy:
        raise ValueError("strategy version is not registered")
    if score_report.get("strategy_id") != strategy_id or score_report.get("version") != version:
        raise ValueError("score does not match strategy")
    if score_report.get("strategy_hash") != strategy_identity(strategy):
        raise ValueError("score does not match registered strategy identity")
    if store.get("strategy_score", score_report.get("score_id")) != score_report:
        raise ValueError("score report is not an immutable locally generated result")
    items, rejected_results = _strategy_evidence(
        store, strategy_id, version, strategy_identity(strategy))
    if (score_report.get("evidence_digest") != digest(items)
            or score_report.get("rejected_results") != rejected_results):
        raise ValueError("score report is stale; regenerate it from current evidence")
    if not score_report.get("eligible"):
        raise ValueError("challenger gate has not passed")
    if target == "active":
        active = [row for row in list_strategies(store) if row["status"] == "active" and strategy_key(row["strategy_id"], row["version"]) != key]
        if active:
            raise ValueError("retire current active strategy before activation")
    status = store.get("strategy_status", key)
    if status and status.get("status") == "retired":
        raise ValueError("retired strategy cannot be promoted")
    if target == "active" and (not status or status.get("status") != "canary"):
        raise ValueError("strategy must complete canary before active")
    store.put("strategy_status", key, {"status": target, "updated_at": utcnow(), "operator": operator})
    store.event("strategy_promoted", {"strategy_id": strategy_id, "version": version,
                                       "target": target, "operator": operator,
                                       "score_digest": digest(score_report)})
    return {**strategy, "status": target}


def retire(store, strategy_id, version, operator):
    if not operator:
        raise ValueError("operator identity is required")
    key = strategy_key(strategy_id, version)
    strategy = store.get("strategy", key)
    if not strategy:
        raise ValueError("strategy version is not registered")
    store.put("strategy_status", key, {"status": "retired", "updated_at": utcnow(), "operator": operator})
    store.event("strategy_retired", {"strategy_id": strategy_id, "version": version, "operator": operator})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["list", "score", "register", "promote", "retire"])
    parser.add_argument("--strategy-hash")
    parser.add_argument("--strategy-id")
    parser.add_argument("--version")
    parser.add_argument("--prompt-hash")
    parser.add_argument("--feature-version", default="market-2")
    parser.add_argument("--policy-hash")
    parser.add_argument("--target", choices=["canary", "active"])
    parser.add_argument("--score-report")
    parser.add_argument("--operator")
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "challenger-latest.json"))
    args = parser.parse_args()
    store = Store(ROOT)
    try:
        if args.command == "list":
            value = list_strategies(store)
        elif args.command == "score":
            config = load_config()
            value = score(store, args.strategy_hash, args.strategy_id, args.version,
                          config.get("challenger_min_samples", 50),
                          config.get("challenger_min_profit_factor", 1.2),
                          config.get("challenger_max_drawdown_ratio", .50))
            save_json(Path(args.output), value)
        elif args.command == "register":
            if not all((args.strategy_id, args.version, args.prompt_hash, args.policy_hash)):
                raise SystemExit("register requires --strategy-id --version --prompt-hash --policy-hash")
            value = register(store, args.strategy_id, args.version, args.prompt_hash,
                             args.feature_version, args.policy_hash, "shadow")
        elif args.command == "promote":
            if not all((args.strategy_id, args.version, args.target, args.score_report, args.operator)):
                raise SystemExit("promote requires --strategy-id --version --target --score-report --operator")
            value = promote(store, args.strategy_id, args.version, args.target,
                             __import__("common").read_json(args.score_report), args.operator)
        else:
            if not all((args.strategy_id, args.version, args.operator)):
                raise SystemExit("retire requires --strategy-id --version --operator")
            retire(store, args.strategy_id, args.version, args.operator)
            value = {"strategy_id": args.strategy_id, "version": args.version, "status": "retired"}
        print(canonical(value))
    finally:
        store.close()
