#!/usr/bin/env python3
"""Strategy Maker (form B): low-frequency LLM parameter suggester (issue #22).

The strategist is the missing upstream of the verification chain: it proposes
versioned parameter candidates, and every candidate must still pass
replay -> canary -> strategy_registry promotion before it can touch live policy.
It never edits `state/config.json`, never places an order and never changes a
running execution.

Its prompt is advisory: it is hashed into every candidate for traceability but is
deliberately NOT part of the registered strategy identity, so editing it does not
require a `strategy_version` bump (issue #19).
"""
import argparse
import copy
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from analytics import summarize
from common import (ROOT, Store, canonical, digest, load_config, read_json, save_json,
                    utcnow, validate_config)
from replay import policy_horizon, replay as run_replay
from regime import policy as regime_policy
from schema import validate
from strategy_registry import list_strategies, register, score
from supervisor import active_prompt_hash, archive_inbox

PROMPT_FILE = "strategist_prompt.md"
DEFAULT_POLICY = {"enabled": True, "max_changes": 8, "candidate_ttl_seconds": 604800}
# Only these keys may ever be proposed. Risk ceilings are intentionally absent.
TUNABLE = {
    "scan_top_n": ("int", 1, 12),
    "min_quote_volume_24h": ("number", 1000000, 100000000000),
    "max_spread_pct": ("number", 0.0001, 0.01),
    "max_entry_deviation_pct": ("number", 0.0005, 0.02),
    "proposal_ttl_seconds": ("int", 30, 900),
    "snapshot_ttl_seconds": ("int", 30, 300),
    "poll_seconds": ("int", 1, 30),
    "cooldown_seconds": ("int", 0, 86400),
    "reduce_at_hours": ("int", 1, 47),
    "close_at_hours": ("int", 2, 168),
    "emergency_move_pct": ("number", 0.005, 0.2),
    "slippage_pct": ("number", 0.0001, 0.01),
    "expected_slippage_pct": ("number", 0.0, 0.01),
    "expected_funding_pct": ("number", 0.0, 0.01),
    "max_friction_r": ("number", 0.01, 1.0),
    # The entry standard and the per-grade risk caps. These were literal dicts inside
    # risk_gate.evaluate() until they became policy, which made them the one part of the
    # geometry a strategy advisor could not reach - while the measured problem (targets
    # at 2.5R, MFE averaging 1.13R) sat exactly there. Bounds mirror common.validate_config.
    "rr_min_strong": ("number", 0.5, 10.0),
    "rr_min_medium": ("number", 0.5, 10.0),
    "rr_min_weak": ("number", 0.5, 10.0),
    # The exit geometry, in ATR and R multiples. These were literals in `replay.py`
    # (1.5*ATR stop, 2.5R/3.5R targets) while the rig scored candidates built from them,
    # so a proposal that moved `rr_min_medium` was simulated with the OLD geometry and
    # produced evidence byte-identical to the incumbent's.
    #
    # Since route B they are not merely the rig's constants: `common.derived_levels`
    # derives the LIVE stop and targets from them, and `risk_gate` refuses any proposal
    # carrying other levels (`geometry_off_policy`). Changing one now moves both the
    # simulation and the traded orders, which is what makes a geometry proposal
    # verifiable; before that, a candidate could move the rig while live take-profits
    # still came from whatever the proposer wrote (settled trades ran tp1_r 2.70-6.52
    # against a 2.5 default) and the reviewer rejected it for simulating a system nobody
    # trades. The stop is the MAX of `stop_atr_mult * ATR` and the friction floor
    # `cost / max_friction_r`, so on a low-volatility symbol (BTC at 1.5*ATR = 0.56%
    # against a 1.80% floor) the floor wins and `stop_atr_mult` stops binding.
    #
    # Two constraints bite together and a proposal must respect both: `tp2_r_mult >=
    # tp1_r_mult` (an inverted ladder collapses every exit to tp2), and `tp1_r_mult` must
    # clear `rr_min_<grade>` at the friction floor with room to spare - `net_rr` is
    # strictly below the gross multiple, so equality admits nothing and
    # `common.validate_config` rejects the pair outright.
    # `tests/test_gate_reachability.py` fails if any of these stop being readable by
    # `replay`; `tests/test_geometry_is_policy.py` pins the rest.
    "stop_atr_mult": ("number", 0.1, 5.0),
    "tp1_r_mult": ("number", 0.5, 10.0),
    "tp2_r_mult": ("number", 0.5, 15.0),
    "risk_cap_strong": ("number", 0.0001, 0.02),
    "risk_cap_medium": ("number", 0.0001, 0.02),
    "risk_cap_weak": ("number", 0.0001, 0.02),
    "challenger_min_samples": ("int", 1, 1000),
    "challenger_min_profit_factor": ("number", 0.5, 10.0),
    "challenger_max_drawdown_ratio": ("number", 0.05, 1.0),
    "canary_max_open_positions": ("int", 1, 3),
    "allow_weak_signals": ("bool", None, None),
    # Which entry template may be traded in which regime. This is STRATEGY, not a market
    # reading: it says what the system is willing to trade at all. It lived only in
    # `state/regime.json`, outside `policy_hash`, which made the single most consequential
    # choice in the book (template B is the main loss source: n=1486, mean -0.4739R,
    # PF 0.256 against template C's PF 3.718) impossible for an advisor to propose AND
    # impossible to verify: two candidates differing only here would share a strategy hash,
    # so their evidence would pool. It is now a policy key, inside `policy_hash`, and
    # `replay` applies it, so a proposal to bar a template produces its own evidence.
    # The shape is `{"<regime label>": ["A"|"B"|"C", ...]}` and all three labels must be
    # present, so a proposal can never clear a regime by omission.
    "disabled_conditions": ("conditions", None, None),
}
FORBIDDEN = ("max_risk_pct", "max_leverage", "max_margin_pct", "max_notional_pct",
             "daily_drawdown_pct", "version", "mode", "strategy_id", "strategy_version",
             "feature_version", "strategy_hash", "prompt_hash")
SYMBOL = {"type": "string", "pattern": "^[A-Z0-9]+-USDT-SWAP$"}
ID = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
CHANGE = {
    "type": "object", "additionalProperties": False,
    "required": ["field", "to", "rationale", "expected_effect"],
    "properties": {
        "field": {"enum": sorted(TUNABLE)},
        # A scalar for every numeric/boolean knob; an object only for
        # `disabled_conditions`, whose value is a map of regime label -> condition list.
        # The precise shape is enforced by `regime.validate_conditions` in `_typed`, which
        # is the same code the live gate runs.
        "to": {"type": ["number", "boolean", "object"]},
        "rationale": {"type": "string", "minLength": 1, "maxLength": 1000},
        "expected_effect": {"type": "string", "minLength": 1, "maxLength": 1000},
    },
}
CANDIDATE = {
    "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "candidate_id", "created_at", "based_on", "changes",
                 "reasoning", "counter_evidence"],
    "properties": {
        "schema_version": {"const": 1},
        "candidate_id": ID,
        "created_at": {"type": "string", "format": "date-time"},
        "based_on": {"type": "object", "additionalProperties": False,
                     "required": ["strategy_id", "strategy_version", "policy_hash"],
                     "properties": {"strategy_id": {"type": "string", "minLength": 1, "maxLength": 64},
                                    "strategy_version": {"type": "string", "minLength": 1, "maxLength": 64},
                                    "policy_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}},
        "changes": {"type": "array", "minItems": 1, "maxItems": 12, "items": CHANGE},
        "symbols_add": {"type": "array", "maxItems": 12, "items": SYMBOL},
        "symbols_remove": {"type": "array", "maxItems": 12, "items": SYMBOL},
        "allow_weak_signals": {"type": "boolean"},
        "grid": {"type": "object", "additionalProperties": False,
                 "properties": {"upper_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
                                "lower_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
                                "grid_num": {"type": "integer", "minimum": 2, "maximum": 170},
                                "pilot_capital_usdt": {"type": "number", "exclusiveMinimum": 0,
                                                       "maximum": 100}}},
        "reasoning": {"type": "string", "minLength": 1, "maxLength": 4000},
        "counter_evidence": {"type": "array", "minItems": 1, "maxItems": 12,
                             "items": {"type": "string", "minLength": 1, "maxLength": 1000}},
    },
}


def prompt_hash():
    return digest(Path(__file__).with_name(PROMPT_FILE).read_text(encoding="utf-8"))


def policy(root=ROOT):
    value = dict(DEFAULT_POLICY)
    path = Path(root) / "state" / "strategist.json"
    if path.exists():
        override = read_json(path)
        if not isinstance(override, dict):
            raise ValueError("state/strategist.json must contain a JSON object")
        value.update(override)
    if not isinstance(value["enabled"], bool):
        raise ValueError("strategist.enabled must be a boolean")
    for key, upper in (("max_changes", 12), ("candidate_ttl_seconds", 2592000)):
        raw = value[key]
        if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= upper:
            raise ValueError("strategist." + key + " must be an integer between 1 and " + str(upper))
    return value


def context(store, config, now=None):
    """Deterministic evidence bundle handed to the strategist."""
    analytics = summarize(store)
    return {"schema_version": 1, "generated_at": utcnow(),
            "strategy": {"strategy_id": config["strategy_id"],
                         "strategy_version": config["strategy_version"],
                         "feature_version": config["feature_version"],
                         "policy_hash": digest(config)},
            "thresholds": {key: config[key] for key in sorted(TUNABLE) if key in config},
            "ceilings": {key: config[key] for key in FORBIDDEN if key in config},
            "symbols": config["symbols"],
            # The effective template bar, per regime. Shown because the Strategist's own
            # evidence now says WHICH template loses money (`analytics.template_groups`:
            # template B is the main loss source) and this is the one lever that can act on
            # that - so it has to be able to see the current setting to propose another one.
            # Read through the gate's own loader, so what it sees is what the gate enforces
            # (including the `state/regime.json` fallback).
            "disabled_conditions": regime_policy(config).get("disabled_conditions"),
            "analytics": analytics,
            "regime": store.get("regime", "latest"),
            "strategies": list_strategies(store),
            "recent_trades": store.all("trade_result")[-20:],
            "strategist_prompt_hash": prompt_hash(),
            "tunable": {key: {"kind": spec[0], "min": spec[1], "max": spec[2]}
                        for key, spec in sorted(TUNABLE.items())},
            "forbidden_fields": list(FORBIDDEN)}


def wake(store, config, value, now=None, force=False):
    """Wake at most once per UTC day; zero tokens when the answer is no."""
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d")
    if not value["enabled"]:
        return {"wake": False, "reason": "strategist disabled in state/strategist.json",
                "context": None}
    if not force and store.get("strategist_run", day):
        return {"wake": False, "reason": "already woken on " + day, "context": None}
    store.put("strategist_run", day, {"day": day, "at": utcnow(),
                                      "strategy_version": config["strategy_version"]})
    store.event("strategist_run", {"day": day, "strategy_version": config["strategy_version"]})
    return {"wake": True, "reason": "daily strategist run", "context": context(store, config, now)}


def _typed(field, value):
    if field not in TUNABLE:
        raise ValueError("field is not tunable: " + str(field))
    kind, low, high = TUNABLE[field]
    if kind == "conditions":
        # The gate's own validator. `regime` imports `common`, so this must be a deferred
        # import in the other direction; the point is that a proposed bar is checked by
        # exactly the code that enforces it, not by a second copy that can drift.
        from regime import validate_conditions
        return validate_conditions(value, field)
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("change " + field + " must be a boolean")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("change " + field + " must be a number")
    if kind == "int":
        if not float(value).is_integer():
            raise ValueError("change " + field + " must be an integer")
        value = int(value)
    if not low <= value <= high:
        raise ValueError("change " + field + " is outside [" + str(low) + ", " + str(high) + "]")
    return value


def apply_candidate(config, candidate, version=None):
    """Build the full candidate configuration; never writes the live file."""
    value = copy.deepcopy(config)
    for change in candidate["changes"]:
        value[change["field"]] = _typed(change["field"], change["to"])
    if candidate.get("allow_weak_signals") is not None:
        value["allow_weak_signals"] = candidate["allow_weak_signals"]
    for symbol in candidate.get("symbols_add", []):
        if symbol not in value["symbols"]:
            value["symbols"].append(symbol)
    for symbol in candidate.get("symbols_remove", []):
        if symbol in value["symbols"]:
            value["symbols"].remove(symbol)
    if not value["symbols"]:
        raise ValueError("candidate removes every symbol")
    if version:
        value["strategy_version"] = version
    return validate_config(value)


def _candidate_path(root, candidate_id):
    return Path(root) / "state" / "analytics" / "candidates" / (candidate_id + "-config.json")


def ingest(store, config, value, candidate, source=None, source_path=None, now=None):
    now = time.time() if now is None else now
    key = candidate.get("candidate_id") if isinstance(candidate, dict) else None
    if not isinstance(key, str) or len(key) != 32:
        key = digest(candidate)[:32]
    existing = store.get("candidate", key)
    if existing:
        # Mailbox files may be replayed; an immutable candidate id is idempotent.
        return {**existing, "duplicate": True}
    try:
        validate(candidate, CANDIDATE)
    except Exception as exc:
        record = {"schema_version": 1, "candidate_id": key, "state": "rejected",
                  "rejection": "invalid_schema: " + str(exc).splitlines()[0][:200],
                  "source": source, "received_at": utcnow(), "prompt_hash": prompt_hash()}
        store.put("candidate", key, record, immutable=True)
        store.event("candidate", record)
        return record
    base = {"schema_version": 1, "candidate_id": candidate["candidate_id"],
            "created_at": candidate["created_at"], "based_on": candidate["based_on"],
            "changes": candidate["changes"], "reasoning": candidate["reasoning"],
            "counter_evidence": candidate["counter_evidence"],
            "symbols_add": candidate.get("symbols_add", []),
            "symbols_remove": candidate.get("symbols_remove", []),
            "allow_weak_signals": candidate.get("allow_weak_signals"),
            "grid": candidate.get("grid"), "prompt_hash": prompt_hash(),
            "source": source, "received_at": utcnow()}
    if len(candidate["changes"]) > value["max_changes"]:
        record = {**base, "state": "rejected", "rejection": "too_many_changes"}
        store.put("candidate", candidate["candidate_id"], record, immutable=True)
        store.event("candidate", record)
        return record
    if (candidate["based_on"]["policy_hash"] != digest(config)
            or candidate["based_on"]["strategy_version"] != config["strategy_version"]
            or candidate["based_on"]["strategy_id"] != config["strategy_id"]):
        record = {**base, "state": "rejected", "rejection": "stale_policy_basis"}
        store.put("candidate", candidate["candidate_id"], record, immutable=True)
        store.event("candidate", record)
        return record
    try:
        derived = apply_candidate(config, candidate)
    except ValueError as exc:
        record = {**base, "state": "rejected", "rejection": "invalid_change: " + str(exc)[:200]}
        store.put("candidate", candidate["candidate_id"], record, immutable=True)
        store.event("candidate", record)
        return record
    record = {**base, "state": "accepted", "derived_policy_hash": digest(derived),
              "diff": config_diff(config, derived)}
    store.put("candidate", candidate["candidate_id"], record, immutable=True)
    store.event("candidate", record)
    archived = _archive(store, source_path)
    return {**record, **({"archived": archived} if archived else {})}


def _archive(store, source_path):
    """Move an ingested candidate file out of the hot inbox (issue #16 discipline)."""
    if not source_path:
        return None
    path = Path(source_path)
    if not path.exists():
        return None
    try:
        return archive_inbox(store.root, path, "candidates")
    except OSError as exc:
        store.event("candidate_archive_failed", {"path": str(path), "reason": str(exc)[:300]})
        return None


def config_diff(base, derived):
    fields = sorted(set(base) | set(derived))
    return [{"field": field, "from": base.get(field), "to": derived.get(field)}
            for field in fields if base.get(field) != derived.get(field)]


def load_candidate(store, candidate_id):
    record = store.get("candidate", candidate_id)
    if not record:
        raise ValueError("unknown candidate: " + candidate_id)
    return record


def stage(store, config, candidate_id, version):
    """Register a shadow challenger version for the candidate configuration."""
    record = load_candidate(store, candidate_id)
    if record["state"] != "accepted":
        raise ValueError("candidate was not accepted: " + record.get("rejection", record["state"]))
    candidate = {"changes": record["changes"], "symbols_add": record["symbols_add"],
                 "symbols_remove": record["symbols_remove"],
                 "allow_weak_signals": record["allow_weak_signals"]}
    derived = apply_candidate(config, candidate, version)
    register(store, derived["strategy_id"], version, active_prompt_hash(),
             derived["feature_version"], digest(derived), "shadow")
    save_json(_candidate_path(store.root, candidate_id), derived)
    store.put("candidate_stage", candidate_id,
              {"candidate_id": candidate_id, "version": version,
               "config_path": str(_candidate_path(store.root, candidate_id)),
               "policy_hash": digest(derived), "at": utcnow()})
    store.event("candidate_staged", {"candidate_id": candidate_id, "version": version,
                                     "policy_hash": digest(derived)})
    return {"candidate_id": candidate_id, "version": version,
            "config_path": str(_candidate_path(store.root, candidate_id)),
            "policy_hash": digest(derived),
            "next": ["python scripts/replay.py --strategy-id %s --strategy-version %s"
                     % (derived["strategy_id"], version),
                     "python scripts/strategy_registry.py score --strategy-id %s --version %s"
                     % (derived["strategy_id"], version)]}


def review(store, config, candidate_id):
    record = load_candidate(store, candidate_id)
    if record["state"] != "accepted":
        raise ValueError("candidate was not accepted: " + record.get("rejection", record["state"]))
    candidate = {"changes": record["changes"], "symbols_add": record["symbols_add"],
                 "symbols_remove": record["symbols_remove"],
                 "allow_weak_signals": record["allow_weak_signals"]}
    derived = apply_candidate(config, candidate)
    return {"candidate_id": candidate_id, "state": record["state"],
            "reasoning": record["reasoning"], "counter_evidence": record["counter_evidence"],
            "diff": config_diff(config, derived), "derived_policy_hash": digest(derived),
            "current_policy_hash": digest(config),
            "note": "review only; state/config.json is never written by this command"}


def record_review(store, config, candidate_id, verdict, reviewer, reason=""):
    """Record a second-model verdict for a staged candidate.

    Promotion requires a `pass` bound to the STAGED POLICY HASH, so a review cannot be
    stale, cannot be reused after the candidate is re-staged, and cannot be transferred to
    a different revision. This is the diversity the operator asked for: a model does not
    get sole authority, because a different model must clear it - and neither of them gets
    the final word, because the evidence gate still decides.
    """
    if verdict not in ("pass", "reject"):
        raise ValueError("verdict must be pass or reject")
    if not reviewer or len(str(reviewer)) < 3:
        raise ValueError("a reviewer identity is required")
    staged = store.get("candidate_stage", candidate_id)
    if not staged:
        raise ValueError("stage the candidate before reviewing it")
    value = {"candidate_id": candidate_id, "version": staged["version"],
             "policy_hash": staged["policy_hash"], "verdict": verdict,
             "reviewer": str(reviewer)[:120], "reason": (reason or "")[:1000],
             "at": utcnow()}
    store.put("strategy_review", candidate_id, value)
    store.event("candidate_reviewed", value)
    return value


def replay_candidate(store, config, candidate_id, horizon=None):
    """Generate a challenger's OWN evidence at the horizon the live policy actually uses.

    Two failure modes meet here, and both produce evidence that looks valid:

    1. `horizon=16` was hardcoded, which at the 900s scan cadence is 4.0 HOURS while the
       policy holds for `close_at_hours=48`. The short window truncated most trades and
       reported the truncation as the candidate's outcome - and it was the FLATTERING
       direction, so the candidate got a score the live system would never reproduce.
    2. Worse, the short window was undetectable downstream: `run_replay` stamps
       `EVIDENCE_MODEL_VERSION` whatever horizon it is given, and `score()` filters on
       that stamp (plus the strategy hash) rather than on `horizon_points`. So a 4-hour
       run is indistinguishable from a 48-hour one to the gate that decides promotions.

    1 is fixed by deriving the default; 2 is fixed by REFUSING a mismatched explicit
    window here, at the only place that mints challenger evidence.
    """
    load_candidate(store, candidate_id)
    staged = store.get("candidate_stage", candidate_id)
    if not staged:
        raise ValueError("stage the candidate first: strategist.py stage <id> --version <v>")
    derived = read_json(staged["config_path"])
    if digest(derived) != staged["policy_hash"]:
        raise ValueError("candidate config no longer matches the staged policy")
    expected = policy_horizon(derived)
    if horizon is None:
        horizon = expected
    elif horizon != expected:
        raise ValueError(
            "candidate evidence must be generated at the policy horizon (%d points); got %d. "
            "A shorter window flatters the strategy and the score gate cannot detect it, "
            "because it filters on simulation_version rather than on horizon_points."
            % (expected, horizon))
    results = run_replay(store, derived["strategy_id"], staged["version"],
                         derived["feature_version"], horizon, derived)
    return {"candidate_id": candidate_id, "version": staged["version"],
            "shadow_results": len(results),
            "report": score(store, strategy_id=derived["strategy_id"], version=staged["version"],
                            min_samples=config.get("challenger_min_samples", 50),
                            min_profit_factor=config.get("challenger_min_profit_factor", 1.2),
                            max_drawdown_ratio=config.get("challenger_max_drawdown_ratio", .5))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["context", "wake", "ingest", "list", "review",
                                            "stage", "replay"])
    parser.add_argument("argument", nargs="?", help="candidate id or JSON path")
    parser.add_argument("--version", help="challenger version for stage")
    parser.add_argument("--horizon", type=int, default=None,
                        help="lookahead in snapshots; default derives from policy close_at_hours")
    parser.add_argument("--force", action="store_true", help="wake even if already run today")
    parser.add_argument("--verdict", choices=["pass", "reject"], help="review verdict to record")
    parser.add_argument("--reviewer", help="who reviewed (model/provider identity)")
    parser.add_argument("--reason", default="", help="why the verdict, for the audit trail")
    parser.add_argument("--output", default=str(Path(ROOT) / "state" / "analytics" / "strategist.json"))
    args = parser.parse_args()
    config = load_config()
    value = policy()
    store = Store()
    try:
        if args.command == "context":
            result = context(store, config)
        elif args.command == "wake":
            result = wake(store, config, value, force=args.force)
        elif args.command == "ingest":
            if not args.argument:
                raise SystemExit("ingest requires a candidate JSON path")
            result = ingest(store, config, value, read_json(args.argument),
                            source=os.path.basename(args.argument), source_path=args.argument)
        elif args.command == "list":
            result = {"candidates": store.all("candidate")}
        elif args.command == "review":
            if args.verdict:
                result = record_review(store, config, args.argument, args.verdict,
                                       args.reviewer, args.reason)
            else:
                result = review(store, config, args.argument)
        elif args.command == "stage":
            if not args.version:
                raise SystemExit("stage requires --version")
            result = stage(store, config, args.argument, args.version)
        else:
            result = replay_candidate(store, config, args.argument, args.horizon)
        print(canonical(result), flush=True)
        if result.get("state") == "rejected":
            raise SystemExit(1)
    finally:
        store.close()


if __name__ == "__main__":
    main()
