#!/usr/bin/env python3
"""Pre-flight a candidate proposal against the very gate that will judge it.

Why this exists: the Proposer prompt hand-mirrored the gate's arithmetic, and drifted
in three separate places, each time silently destroying proposals that looked legal:

  - the cost formula (`2*taker+funding_reserve` vs the calibrated model),
  - the risk ceiling (the prompt omitted the regime multiplier, so proposals sitting at
    the strength cap were refused as `risk_budget_exceeded`),
  - the ATR stop floor (never mentioned in the prompt at all, yet the gate refuses any
    stop closer to entry than one ATR: `sl_inside_atr`).

Restating a rule by hand in a prompt guarantees it eventually disagrees with the code.
So instead of a fourth patch, this runs the real gate and prints both its verdict and
the derived numbers, giving the Proposer the actual limits rather than prose about them.

Reproduces `Supervisor.submit` exactly: schema validation, identity match, snapshot
lookup, then `evaluate(proposal, snapshot.price, config, snapshot, regime)`.

Read-only: writes no state, places no order, changes no policy. Exit 0 when the gate
would accept, 1 otherwise.
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (ROOT, Store, canonical, derived_levels, load_config, read_json,
                    stop_atr_mult, timestamp)
from regime import gate_view
from risk_gate import _strength_value, estimated_cost_fraction, evaluate
from schema import PROPOSAL, validate

# No local tables here: the ceiling and the entry standard are read from the same
# accessors `evaluate` uses. A private copy would print a limit the gate is not
# enforcing the moment configuration changes - and it did: with `rr_min_medium`
# configured to 1.2 this file still reported 2.5 from its own literal.


def limits(proposal, config, snapshot, regime=None):
    """The exact numbers the Proposer has to satisfy, derived rather than restated.

    The regime multiplier is resolved through `gate_view`, the same function `evaluate`
    uses, so a stale or missing regime yields NEUTRAL here exactly as it does there.
    Reading `snapshot["regime"]["risk_multiplier"]` directly would print a limit the gate
    is not actually enforcing - the very two-places-disagree defect this tool exists to
    remove.
    """
    view = gate_view(regime, time.time())
    multiplier = float(view.get("risk_multiplier", 1.0))
    strength = proposal.get("signal_strength")
    cost = estimated_cost_fraction(config)
    entry = float(proposal.get("entry_price") or 0)
    atr = float(((snapshot or {}).get("features") or {}).get("atr") or 0)
    friction_budget = config.get("max_friction_r", 0.10)
    # Route B: the exit levels are derived from policy, and the gate refuses anything
    # else (`geometry_off_policy`). Printing them here is what keeps the Proposer from
    # having to reproduce the derivation - restating a rule by hand in a prompt is how
    # the cost formula, the risk ceiling and the ATR floor each drifted apart before.
    geometry = None
    if snapshot is not None and entry > 0 and atr > 0:
        direction = proposal.get("direction") or "long"
        levels = derived_levels(entry, atr, direction, config)
        geometry = {
            "note": "use these EXACT levels (round to tickSz); the gate refuses any other",
            "stop_loss": levels["stop_loss"], "tp1": levels["tp1"], "tp2": levels["tp2"],
            "risk": levels["risk"],
            "risk_pct": levels["risk"] / entry,
            "binding_floor": ("friction" if levels["risk"] > atr * stop_atr_mult(config)
                              else "atr"),
            "atr_stop_pct": (atr * stop_atr_mult(config)) / entry,
            "friction_floor_pct": (cost / friction_budget) if friction_budget > 0 else 0.0,
            "stop_atr_mult": levels["stop_atr_mult"],
            "tp1_r_mult": levels["tp1_r_mult"], "tp2_r_mult": levels["tp2_r_mult"],
        }
    return {
        "cost_fraction": cost,
        # risk ceiling: the multiplier shrinks the ALLOWANCE, not just the position
        "risk_limit": min(config["max_risk_pct"], _strength_value(config, "risk_cap", strength)) * multiplier,
        "risk_multiplier": multiplier,
        "regime_state": view.get("state"),
        "regime_label": view.get("label"),
        "rr_threshold": _strength_value(config, "rr_min", strength),
        # stop floors: one from friction, one from volatility - the binding one wins
        "min_stop_distance_pct": cost / friction_budget if friction_budget > 0 else 0.0,
        "min_stop_distance_atr": atr,
        "min_stop_distance_atr_pct": (atr / entry) if entry > 0 else 0.0,
        "geometry": geometry,
        "snapshot_age_seconds": (utcnow_ts() - timestamp(snapshot["created_at"])) if snapshot else None,
        "snapshot_ttl_seconds": config["snapshot_ttl_seconds"],
        "max_entry_deviation_pct": config.get("max_entry_deviation_pct", .005),
    }


def utcnow_ts():
    from common import utcnow
    return timestamp(utcnow())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="candidate proposal JSON file, or - for stdin")
    parser.add_argument("--quiet", action="store_true", help="print only ok and errors")
    args = parser.parse_args()
    try:
        proposal = (json.loads(sys.stdin.read()) if args.path == "-"
                    else read_json(args.path))
    except Exception as exc:
        print(canonical({"ok": False, "errors": ["unreadable: " + str(exc)[:200]]}))
        return 1

    config = load_config()
    report = {"ok": False, "errors": [], "limits": None}
    try:
        validate(proposal, PROPOSAL)
    except Exception as exc:
        report["errors"].append("invalid_schema: " + str(exc).splitlines()[0])
        print(canonical(report))
        return 1

    body = dict(proposal)
    body.setdefault("strategy_version", config["strategy_version"])
    body.setdefault("feature_version", config["feature_version"])
    if (body["strategy_version"] != config["strategy_version"]
            or body["feature_version"] != config["feature_version"]):
        report["errors"].append("strategy_identity_mismatch: proposal declares "
                                "%s/%s, active policy is %s/%s"
                                % (body["strategy_version"], body["feature_version"],
                                   config["strategy_version"], config["feature_version"]))
        print(canonical(report))
        return 1

    store = Store(ROOT)
    try:
        snapshot = store.get("snapshot", body["snapshot_id"])
        regime = store.get("regime", "latest")
    finally:
        store.close()
    if not snapshot:
        report["errors"].append("snapshot_not_found: %s did not come from "
                                "`supervisor.py scan` in this run" % body["snapshot_id"])
        print(canonical(report))
        return 1

    gate = evaluate(body, snapshot["price"], config, snapshot, regime=regime)
    report["ok"] = gate["ok"]
    report["errors"] = gate["errors"]
    report["calculated_rr"] = gate["calculated_rr"]
    report["limits"] = limits(body, config, snapshot, regime)
    if not args.quiet:
        report["note"] = ("ok:true means the ingest gate accepts this exact proposal. "
                          "Any later edit changes its hash, so re-run this check after "
                          "editing.")
    print(canonical(report))
    return 0 if gate["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
