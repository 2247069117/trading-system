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

from adopt import adopt, adopt_staged, rollback_config, validate_staged
from strategist import replay_candidate
from common import (ROOT, Store, canonical, digest, load_config, read_json, save_json,
                    utcnow, validate_config)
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


def _staged_config(store, version):
    """The config a staged candidate was scored and reviewed against.

    Read from `candidate_stage.config_path` rather than re-derived from the candidate's
    `changes`: that file is what `replay` simulated, so it is the only thing whose evidence
    the score report can be describing. Re-deriving would let a live-config drift silently
    enter a version whose evidence never covered it.

    Returns None when there is no staged config, or when the file no longer hashes to the
    `policy_hash` the review is bound to (a revision that was re-staged or edited).
    """
    for staged in store.all("candidate_stage"):
        if staged.get("version") != version:
            continue
        try:
            config = read_json(staged.get("config_path"))
        except (OSError, ValueError, TypeError):
            return None
        if digest(config) != staged.get("policy_hash"):
            return None
        return {"version": version, "config": config,
                "candidate_id": staged.get("candidate_id"),
                "policy_hash": staged.get("policy_hash")}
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
        staged = _staged_config(store, version)
        if staged is None:
            raise ValueError("cannot promote %s: no staged candidate config matching its "
                             "reviewed policy hash" % version)
        # The live policy belonging to THIS store. Falling back to the module-level ROOT
        # would let a caller act on a store whose config file is somewhere else entirely.
        live = config if config is not None else load_config(store.root)
        # Validate BEFORE anything changes. Promoting first and writing second would be
        # fail-OPEN: a write that failed after `promote` had already flipped the registry
        # would leave the live file naming the promoted version, and the next
        # `supervisor.tick` would re-register it and run it - through the gate that exists
        # to stop exactly that. So every predictable refusal is raised here, while the
        # system is still in its previous state.
        candidate, _ = validate_staged(store, live, staged["config"])
        if decision.get("retire"):
            retire(store, "baseline", decision["retire"], operator)
        result = promote(store, "baseline", version, "active", report, operator)
        # THE LAST HOP. `register -> score -> promote` is pure bookkeeping: nothing in the
        # registry chain writes `state/config.json`, and the running system reads its policy
        # from that file. Promoting without adopting therefore changes a label and NOTHING
        # else - measured with a probe on this exact path: `adopt()` called 0 times, the
        # live config byte-identical afterwards, while the decision still reported
        # `applied: true`. Worse, the very next `supervisor.tick` re-registers the version
        # the FILE names and retires the one just promoted (`register` keeps `active`
        # exclusive by construction), so the promotion was not merely inert - it was undone.
        #
        # The STAGED config is written verbatim: it is what the reviewer reviewed and what
        # `replay` scored, so anything else would make the score report describe a system
        # that does not run.
        adopted = adopt_staged(store, live, candidate, operator,
                               reason="promote %s: %s" % (version, decision.get("reason") or ""))
        return {**decision, "applied": True, "status": result["status"],
                "adopted": adopted["adopted"], "from": adopted["from"],
                "changes": adopted["changes"]}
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
        live = config if config is not None else load_config(store.root)
        changes = {key: previous[key] for key in TUNABLE
                   if key in previous and live.get(key) != previous[key]}
        result = adopt(store, live, changes, operator,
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


def _record_stall(store, staged, version, reason):
    """Remember a candidate that cannot mint evidence, so it is diagnosed once, not per tick."""
    store.put("candidate_stall", staged["candidate_id"],
              {"schema_version": 1, "candidate_id": staged["candidate_id"],
               "version": version, "reason": str(reason)[:300], "at": utcnow()})


def _stall_diagnosis(staged):
    """Why a candidate's replay admitted no snapshot, and whether retrying could help.

    The common cause is a self-locking entry standard: with live geometry derived from
    `tp1_r_mult` (route B), a target at or below `rr_min` makes `net_rr` fail at every stop
    distance, so the gate refuses every proposal and the replay mints nothing. Running the
    candidate's own config through `validate_config` names that exactly, which is the
    difference between "0 evidence" and "this candidate can never trade".

    `permanent` matters because the caller records the diagnosis and stops re-replaying:
    a config that fails validation can never change (a candidate's derived config is
    immutable and its id is a digest of it), whereas "no snapshots yet" clears itself.
    """
    try:
        derived = read_json(staged["config_path"])
    except (OSError, ValueError, KeyError) as exc:
        return {"reason": "candidate config unreadable: %s" % exc, "permanent": False}
    try:
        validate_config(derived)
    except ValueError as exc:
        return {"reason": "invalid candidate config: " + str(exc).splitlines()[0][:300],
                "permanent": True}
    except Exception as exc:                     # a malformed file is a stall too
        return {"reason": "candidate config rejected: %s" % exc, "permanent": False}
    return {"reason": ("config passes validate_config but the replay admitted no snapshot: "
                       "the entry standard is unreachable at this candidate's geometry or "
                       "symbol set"),
            "permanent": False}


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
    prepared, skipped, stalled = [], [], []
    replayed = 0                              # full replays spent this tick, not candidates
    for staged in sorted(store.all("candidate_stage"), key=lambda item: item.get("version", "")):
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
        # A permanently stalled candidate was diagnosed on an earlier tick. Its config is
        # immutable, so the conclusion cannot change: re-replaying it would burn a full
        # replay (minutes of work) to print the same line again. Report the recorded reason
        # instead - `baseline-14` printed the identical message sixteen times this way.
        recorded = store.get("candidate_stall", staged["candidate_id"])
        if recorded:
            stalled.append({"version": version, "candidate_id": staged["candidate_id"],
                            "permanent": True, "already_recorded": True,
                            "reason": recorded.get("reason"),
                            "at": recorded.get("at"),
                            "detail": "diagnosed on an earlier tick; not re-replayed"})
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
        if replayed >= limit:
            skipped.append({"version": version, "reason": "limit reached"})
            continue
        try:
            result = replay_candidate(store, config, staged["candidate_id"])
        except ValueError as exc:
            # A per-candidate refusal (unregistered version, staged-policy digest mismatch)
            # is deterministic in the candidate's immutable inputs, so it is recorded once
            # instead of failing the whole tick every six hours. `replay_candidate` raises
            # rather than returning empty, which is why this is separate from the zero-mint
            # case below.
            _record_stall(store, staged, version, exc)
            stalled.append({"version": version, "candidate_id": staged["candidate_id"],
                            "evidence_before": have, "shadow_results": 0, "permanent": True,
                            "reason": "replay refused this candidate: %s" % str(exc)[:200],
                            "detail": "recorded; not retried, because it cannot change"})
            continue
        replayed += 1
        minted = int(result.get("shadow_results") or 0)
        # `shadow_results` counts the candidates the replay was able to CONSTRUCT, not the
        # rows it wrote, so zero means `replay._candidate` refused every snapshot in the
        # store - the candidate's own entry standard is unreachable. That is a permanent
        # stall, not progress, and reporting it as "generated evidence: 0 -> 0" is how a
        # candidate that can never be promoted looked like a healthy tick. Baseline-14 did
        # exactly this for sixteen runs: `tp1_r_mult=1.5` against `rr_min=1.5` yields a net
        # R:R of 1.2727 at the friction-floor stop, below the standard at every distance,
        # so the gate refuses everything and no amount of re-replaying will change it.
        # Diagnose it here so the caller can say what is wrong instead of printing a zero.
        if minted == 0 and have == 0:
            diagnosis = _stall_diagnosis(staged)
            # Record a PERMANENT stall so the next tick does not spend another full replay
            # reaching the same conclusion. The candidate's derived config is immutable and
            # its id is a digest of it, so "invalid config" can never become valid; a
            # transient stall (no snapshots yet) is deliberately not recorded.
            if diagnosis["permanent"]:
                _record_stall(store, staged, version, diagnosis["reason"])
            stalled.append({"version": version, "candidate_id": staged["candidate_id"],
                            "evidence_before": have, "shadow_results": 0,
                            "permanent": diagnosis["permanent"],
                            "reason": diagnosis["reason"],
                            "detail": "the candidate's entry standard admitted no snapshot; "
                                      "re-replaying cannot change this"})
            continue
        prepared.append({"version": version, "candidate_id": staged["candidate_id"],
                         "evidence_before": have,
                         "shadow_results": minted,
                         "eligible": (result.get("report") or {}).get("eligible")})
    return {"schema_version": 1, "generated_at": utcnow(), "prepared": prepared,
            "stalled": stalled, "skipped": skipped}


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
            # Stalled candidates stay quiet in the monitor (a condition it cannot fix must not
            # be reprinted every tick), so surface them here instead of losing them.
            stalls = store.all("candidate_stall")
            if stalls:
                value["stalled"] = sorted(
                    ({"version": row.get("version"), "reason": row.get("reason"),
                      "at": row.get("at")} for row in stalls),
                    key=lambda row: row.get("at") or "")
        elif args.command == "prepare":
            value = prepare(store, config, policy(), limit=args.limit)
        else:
            value = run(store, config, policy(), execute=args.execute)
            if args.command == "run":
                save_json(Path(args.output), value)
        print(canonical(value))
    finally:
        store.close()
