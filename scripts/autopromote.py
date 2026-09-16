"""Unattended strategy promotion and rollback: the authority is the evidence, not a model.

The committee (strategist) PROPOSES and the reviewer REVIEWS, but neither signs off. This
module is what signs off, and it only ever reads numbers:

    staged challenger --replay evidence--> score gate --> canary --> active
                                                     |
                              live results ----------> rollback if worse than the
                                                      version it replaced

Three properties make that safe to run unattended:

1. **Off by default.** `auto_promote_enabled` absent means every call decides `none`, so
   wiring the cron cannot change live strategy by itself.
2. **It never relaxes a gate; it only calls the existing ones.** Promotion goes through
   `strategy_registry.promote`, which re-checks the score report, its evidence digest, the
   eligibility flag and the canary-before-active ordering. A bug here cannot bypass them.
3. **Rollback is bounded and recorded.** At most one rollback per promotion, requiring
   `rollback_min_samples` settled trades on BOTH versions, and the reversal is an event
   with the numbers that justified it.

A model can propose anything; only these numbers can change what is live.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from adopt import adopt, rollback_config
from strategist import replay_candidate
from common import (ROOT, Store, canonical, digest, load_config, read_json, save_json,
                    utcnow)
from strategy_registry import (EVIDENCE_MODEL_VERSION, current_status, list_strategies,
                               promote, retire, score, strategy_identity, strategy_key)


def _live_results(store, strategy):
    """Settled live trades attributable to one registered version."""
    expected = strategy_identity(strategy)
    return [row for row in store.all("trade_result")
            if row.get("strategy_hash") == expected]


def _mean(values):
    return sum(values) / len(values) if values else 0.0


def _live_stats(store, strategy):
    rows = _live_results(store, strategy)
    pnls = [float(row.get("net_pnl") or 0) for row in rows]
    return {"version": strategy["version"], "trades": len(pnls),
            "mean_net_pnl": _mean(pnls), "total_net_pnl": sum(pnls),
            "recency": max((row.get("closed_at") or "" for row in rows), default="")}


def _score_report(store, config, strategy):
    """A fresh score for this registered identity, or the reason it cannot be scored."""
    try:
        report = score(store, None, strategy["strategy_id"], strategy["version"],
                       config.get("challenger_min_samples", 50),
                       config.get("challenger_min_profit_factor", 1.2),
                       config.get("challenger_max_drawdown_ratio", .50))
    except ValueError as exc:
        return None, str(exc)
    return report, report.get("reason")


def _persist_score(store, report):
    """Scores must be locally generated immutable objects before promote() will accept one."""
    key = report.get("score_id")
    if key and store.get("strategy_score", key) != report:
        store.put("strategy_score", key, report, immutable=True)
    return key


def review_verdict(store, version):
    """The review bound to this version's STAGED policy hash, if any.

    Binding matters: an unbound verdict could be replayed after the candidate changed, so a
    `pass` only counts for the exact revision it was written against.
    """
    for staged in store.all("candidate_stage"):
        if staged.get("version") != version:
            continue
        review = store.get("strategy_review", staged.get("candidate_id"))
        if review and review.get("policy_hash") == staged.get("policy_hash"):
            return review
    return None


def decide(store, config, policy=None):
    """Return the single action the evidence supports, or `none` with a reason."""
    policy = policy or {}
    if not policy.get("auto_promote_enabled"):
        return {"action": "none", "reason": "auto promotion is disabled (absent = off)"}
    rows = list_strategies(store)
    if not rows:
        return {"action": "none", "reason": "no registered strategies"}
    by_status = {}
    for row in rows:
        by_status.setdefault(row["status"], []).append(row)
    active = by_status.get("active", [])
    min_samples = int(policy.get("rollback_min_samples", 5))
    margin = float(policy.get("rollback_margin_usdt", 0.02))

    # --- 1. Protect first: is the live incumbent worse than the version it replaced? ---
    for incumbent in active:
        if store.get("strategy_rollback", strategy_key(incumbent["strategy_id"], incumbent["version"])):
            continue                                  # already rolled back once; no oscillation
        current = _live_stats(store, incumbent)
        if current["trades"] < min_samples:
            continue
        predecessors = [row for row in by_status.get("retired", [])
                        if row["strategy_id"] == incumbent["strategy_id"]]
        baseline = None
        for row in predecessors:
            stats = _live_stats(store, row)
            if stats["trades"] >= min_samples and (baseline is None
                                                   or stats["mean_net_pnl"] > baseline["mean_net_pnl"]):
                baseline = stats
        if baseline and current["mean_net_pnl"] < baseline["mean_net_pnl"] - margin:
            return {"action": "rollback", "reason": "incumbent underperforms the version it "
                    "replaced", "incumbent": current, "baseline": baseline,
                    "detail": "%.4f vs %.4f mean net PnL over %d/%d settled trades"
                              % (current["mean_net_pnl"], baseline["mean_net_pnl"],
                                 current["trades"], baseline["trades"])}

    # --- 2. Advance a canary that has cleared the same gate, replacing the incumbent ---
    require_review = policy.get("require_review", True)
    for candidate in by_status.get("canary", []):
        report, reason = _score_report(store, config, candidate)
        if not report or not report.get("eligible"):
            continue
        if require_review:
            review = review_verdict(store, candidate["version"])
            if not review or review.get("verdict") != "pass":
                continue                      # a second model has not cleared this revision
        if not active:
            return {"action": "promote_active", "reason": "canary cleared the gate and no "
                    "strategy is active", "version": candidate["version"],
                    "score_id": report.get("score_id"), "score_reason": reason}
        incumbent = active[0]
        if candidate["version"] != incumbent["version"]:
            return {"action": "promote_active", "reason": "canary cleared the gate",
                    "version": candidate["version"], "score_id": report.get("score_id"),
                    "retire": incumbent["version"], "score_reason": reason}

    # --- 3. Move an eligible shadow challenger into canary ---
    for candidate in by_status.get("shadow", []):
        report, reason = _score_report(store, config, candidate)
        if not report or not report.get("eligible"):
            continue
        if require_review:
            review = review_verdict(store, candidate["version"])
            if not review or review.get("verdict") != "pass":
                continue                      # a second model has not cleared this revision
        return {"action": "promote_canary", "reason": "challenger cleared the evidence gate",
                "version": candidate["version"], "score_id": report.get("score_id"),
                "score_reason": reason,
                "score": {k: report.get(k) for k in ("samples", "profit_factor",
                                                     "max_drawdown_ratio", "expectancy")}}

    return {"action": "none", "reason": "no candidate cleared its evidence gate"}


def apply(store, decision, operator="auto-committee", config=None):
    """Execute a decision. `config` supplies the gate thresholds; without it the
    registry defaults apply, which would make a rollback fail its own gate."""
    """Execute a decision through the existing gates. Never loosens one."""
    action = decision.get("action")
    if action == "none":
        return {**decision, "applied": False}
    if action == "promote_canary":
        report = store.get("strategy_score", decision["score_id"])
        version = decision["version"]
        result = promote(store, "baseline", version, "canary", report, operator)
        return {**decision, "applied": True, "status": result["status"]}
    if action == "promote_active":
        report = store.get("strategy_score", decision["score_id"])
        version = decision["version"]
        if decision.get("retire"):
            retire(store, "baseline", decision["retire"], operator)
        result = promote(store, "baseline", version, "active", report, operator)
        return {**decision, "applied": True, "status": result["status"]}
    if action == "rollback":
        # Reverting is an append-only operation: `promote` refuses retired versions by
        # design, so instead of un-retiring the old one we re-adopt its policy under a new
        # version number. That keeps the history auditable and the reversal legible.
        incumbent = decision["incumbent"]["version"]
        baseline = decision["baseline"]["version"]
        previous = rollback_config(store, baseline)
        if not previous:
            raise ValueError("cannot roll back: no stashed config for " + baseline)
        from strategist import TUNABLE
        changes = {key: previous[key] for key in TUNABLE
                   if key in previous and (config or {}).get(key) != previous[key]}
        result = adopt(store, config or load_config(), changes, operator,
                       reason="rollback from %s: %s" % (incumbent, decision.get("detail") or ""))
        # Mark the promotion we reversed, so the same version is never rolled back twice
        # and the two cannot oscillate.
        store.put("strategy_rollback", strategy_key("baseline", incumbent),
                  {"at": utcnow(), "by": operator, "reason": decision.get("detail"),
                   "reverted_to_version": result["adopted"]})
        store.event("strategy_rollback", {"from": incumbent, "reverted_to": baseline,
                                          "new_version": result["adopted"], "by": operator,
                                          "detail": decision.get("detail")})
        return {**decision, "applied": True, "adopted": result["adopted"]}
    raise ValueError("unknown action: " + str(action))


def run(store, config, policy=None, execute=False):
    """Decide, optionally persist the score, and optionally apply."""
    decision = decide(store, config, policy)
    if execute and decision.get("score_id"):
        report, _ = _score_report(store, config,
                                  {"strategy_id": "baseline", "version": decision["version"]})
        if report:
            _persist_score(store, report)
    if execute:
        return apply(store, decision, config=config)
    return decision


def policy():
    """Read the auto-promotion policy. A missing file is the safe default: off."""
    from common import read_json
    path = ROOT / "state" / "autopromote.json"
    if not Path(path).exists():
        return {}
    return read_json(path) or {}


def prepare(store, config, policy=None, limit=1):
    """Mint the evidence a staged candidate needs before it can be scored at all.

    Nothing else in the system produces this. `replay_candidate` is reachable only from the
    strategist CLI, so a freshly staged challenger sits at the score gate with `sample_size
    0` forever: `decide()` returns `none`, every run exits 0, and the loop looks healthy
    while never promoting anything. That is the same failure shape this project keeps
    finding - a chain that appears complete because each component exits successfully.

    Deterministic and model-free: it calls the existing replay at the POLICY horizon and
    reports what it added. Bounded by `limit`, because a full replay is minutes of work and
    a candidate does not become more correct by being replayed twice in one tick.
    """
    policy = policy or {}
    if not policy.get("auto_promote_enabled", False):
        return {"schema_version": 1, "generated_at": utcnow(), "prepared": [],
                "reason": "auto promotion is disabled (absent = off)"}
    min_samples = int(config.get("challenger_min_samples", 50))
    prepared, skipped = [], []
    for staged in sorted(store.all("candidate_stage"), key=lambda item: item.get("version", "")):
        if len(prepared) >= limit:
            skipped.append({"version": staged.get("version"), "reason": "limit reached"})
            continue
        version = staged.get("version")
        # `stage()` records only version/config_path/policy_hash, so the strategy_id must
        # come from the candidate's own derived config - the same file `replay_candidate`
        # reads. Defaulting it to "" here silently produced a "not registered" skip for
        # every candidate, which is the quiet-stall shape this function exists to remove.
        try:
            strategy_id = read_json(staged["config_path"]).get("strategy_id")
        except (OSError, ValueError, KeyError):
            strategy_id = None
        if not strategy_id:
            candidate = store.get("candidate", staged.get("candidate_id")) or {}
            strategy_id = ((candidate.get("based_on") or {}).get("strategy_id")
                           or config.get("strategy_id"))
        key = strategy_key(strategy_id or "", version)
        strategy = store.get("strategy", key)
        if not strategy:
            skipped.append({"version": version, "strategy_id": strategy_id,
                            "reason": "not registered"})
            continue
        # The status lives in its own record; reading it off the strategy row yields None and
        # would classify every candidate as already decided.
        status = current_status(store, key)
        if status not in ("shadow", "canary"):
            skipped.append({"version": version, "status": status, "reason": "already decided"})
            continue
        try:
            report = score(store, None, strategy["strategy_id"], version, min_samples,
                           config.get("challenger_min_profit_factor", 1.2),
                           config.get("challenger_max_drawdown_ratio", .50))
        except ValueError as exc:
            skipped.append({"version": version, "reason": str(exc)})
            continue
        have = (report.get("stats") or {}).get("trades", 0)
        if have >= min_samples:
            skipped.append({"version": version, "evidence": have,
                            "reason": "already has enough evidence"})
            continue
        result = replay_candidate(store, config, staged["candidate_id"])
        prepared.append({"version": version, "candidate_id": staged["candidate_id"],
                         "evidence_before": have,
                         "shadow_results": result.get("shadow_results"),
                         "eligible": (result.get("report") or {}).get("eligible")})
    return {"schema_version": 1, "generated_at": utcnow(), "prepared": prepared,
            "skipped": skipped}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["decide", "run", "status", "prepare"])
    parser.add_argument("--execute", action="store_true",
                        help="apply the decision (default: dry-run, report only)")
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "autopromote.json"))
    parser.add_argument("--limit", type=int, default=1,
                        help="how many candidates to replay evidence for in one tick")
    args = parser.parse_args()
    config = load_config()
    store = Store(ROOT)
    try:
        if args.command == "status":
            value = {"strategies": list_strategies(store), "policy": policy()}
        elif args.command == "prepare":
            value = prepare(store, config, policy(), limit=args.limit)
        else:
            value = run(store, config, policy(), execute=args.execute)
            if args.command == "run":
                save_json(Path(args.output), value)
        print(canonical(value))
    finally:
        store.close()
