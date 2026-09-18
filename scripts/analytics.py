#!/usr/bin/env python3
"""Read-only trade performance summary; never changes production policy.

Grouping carries `condition` (the A/B/C entry template) and the market `regime` label,
because those are the two dimensions that say WHICH part of the strategy is losing. The
Strategist reads this report as its only evidence base, and without those keys a template
that loses on every trade is invisible to it: measured 2026-09-18, template B showed a
0.9% win rate over 114 `strong` candidates while the report grouped only by
symbol x direction, so no amount of model capability could have found it. A report that
cannot show the loss cannot support a proposal that fixes it.
"""
import argparse
import math
from collections import defaultdict
from pathlib import Path

from common import ROOT, Store, save_json, timestamp, utcnow


def _regime_label_at(store, when):
    """The market regime label in force at `when`, from the sealed regime records.

    Regime is not stored on the trade itself - the gate embeds it in the verdict, not in
    the settlement - so it is recovered by matching the trade's close time against the
    regime event stream. Returns None when no record covers the moment, which is stated
    as `unknown` rather than guessed.
    """
    if when is None:
        return None
    try:
        moment = float(when)
    except (TypeError, ValueError):
        try:
            moment = timestamp(when)
        except (TypeError, ValueError):
            return None
    label = None
    for event in store.events("regime"):
        payload = event.get("payload") or {}
        at = event.get("at")
        if not at or not payload.get("label"):
            continue
        try:
            stamp = timestamp(at)
        except (TypeError, ValueError):
            continue
        if stamp <= moment:
            label = payload["label"]
        else:
            break
    return label


def _condition_of(store, result, executions):
    """The entry template a settled trade came from, via its execution's proposal.

    Keyed by `proposal_id`, not by the execution's own id: `trade_result.proposal_id` and
    `execution.id` are different identifiers, and joining on the latter silently produced
    `condition: None` for every live trade.
    """
    execution = executions.get(result.get("proposal_id"))
    proposal = (execution or {}).get("proposal") or {}
    return proposal.get("condition")


def summarize(store):
    results = store.all("trade_result")
    shadow_results = store.all("shadow_result")
    executions = {row.get("proposal_id"): row for row in store.all("execution")}
    groups = defaultdict(list)
    for result in results:
        groups[(result.get("symbol"), result.get("direction"), result.get("strategy_hash"),
                _condition_of(store, result, executions),
                _regime_label_at(store, result.get("closed_at")))].append(result)
    rows = []
    for (symbol, direction, strategy_hash, condition, regime), items in sorted(
            groups.items(), key=lambda pair: tuple(str(v) for v in pair[0])):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        losses = [abs(value) for value in pnls if value < 0]
        net_pnl = sum(pnls)
        profit_factor = sum(wins) / sum(losses) if losses else (math.inf if wins else 0.0)
        estimated = sum(1 for item in items if item.get("estimated"))
        rows.append({"symbol": symbol, "direction": direction, "strategy_hash": strategy_hash,
                     "condition": condition, "regime": regime,
                     "trades": len(items), "wins": len(wins), "win_rate": len(wins)/len(items),
                     "estimated_trades": estimated, "fill_backed_trades": len(items) - estimated,
                     "net_pnl": net_pnl, "avg_net_pnl": net_pnl/len(items),
                     "profit_factor": None if math.isinf(profit_factor) else profit_factor,
                     "sample_status": "insufficient" if len(items) < 10 else "monitoring",
                     "avg_mfe_pct": sum(float(item.get("mfe_pct") or 0) for item in items)/len(items),
                     "avg_mae_pct": sum(float(item.get("mae_pct") or 0) for item in items)/len(items),
                     "exit_reasons": {reason: sum(1 for item in items if item.get("exit_reason") == reason)
                                      for reason in sorted({item.get("exit_reason") for item in items})}})
    candidates = []
    for row in rows:
        # Equity-delta estimates keep the sample complete but never drive a
        # parameter candidate: those require exchange-fill-backed results only.
        if row["fill_backed_trades"] >= 20 and row["net_pnl"] < 0:
            row["sample_status"] = "review_candidate"
            candidates.append({"type": "review_underperformer", "action": "observe_and_backtest",
                               "symbol": row["symbol"], "direction": row["direction"],
                               "strategy_hash": row["strategy_hash"], "basis": row})
        elif row["fill_backed_trades"] >= 20 and row["net_pnl"] > 0:
            row["sample_status"] = "candidate_only"
            candidates.append({"type": "review_outperformer", "action": "shadow_validate",
                               "symbol": row["symbol"], "direction": row["direction"],
                               "strategy_hash": row["strategy_hash"], "basis": row})
    shadow_groups = defaultdict(list)
    for result in shadow_results:
        # Group by the evidence model and the unit as well as the symbol: an R-denominated
        # record and a pre-model-6 PRICE-MOVE record are not addable, and summing them
        # would recreate the very defect this reporting path was fixed for. `condition` is
        # carried here too, because a template-level verdict ("B loses on every regime")
        # is only visible with it - that is the finding this key exists to expose.
        shadow_groups[(result.get("symbol"), result.get("direction"), result.get("strategy_hash"),
                       result.get("simulation_version"), result.get("unit"),
                       result.get("condition"))].append(result)
    shadow_rows = []
    for (symbol, direction, strategy_hash, model, unit, condition), items in sorted(
            shadow_groups.items(), key=lambda pair: tuple(str(v) for v in pair[0])):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        # Replay outcomes are in R (a multiple of what each trade risked); live results are
        # in USDT. They are grouped separately and never summed together. Records written
        # before model 6 carry no unit and hold price moves, which is stated explicitly
        # rather than being silently treated as R.
        shadow_rows.append({"symbol": symbol, "direction": direction, "strategy_hash": strategy_hash,
                            "condition": condition,
                            "trades": len(items), "wins": len(wins), "win_rate": len(wins)/len(items),
                            "net_pnl": sum(pnls), "avg_net_pnl": sum(pnls)/len(items),
                            "simulation_version": model,
                            "unit": unit or "price-move (pre-model-6)",
                            "sample_status": "insufficient" if len(items) < 30 else "shadow_ready"})
    # Template-level rollup: one row per entry template per UNIT, so "which template loses"
    # is readable without summing 30 symbol-level rows by hand. Split by unit for the same
    # reason `shadow_groups` is: R and the pre-model-6 price moves are not addable, and a
    # template rollup that mixed them would report a total that means nothing.
    template_groups = defaultdict(list)
    for result in shadow_results:
        if result.get("condition"):
            template_groups[(result["condition"], result.get("unit"))].append(result)
    template_rows = []
    for (condition, unit), items in sorted(template_groups.items(),
                                           key=lambda pair: tuple(str(v) for v in pair[0])):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        losses = [abs(value) for value in pnls if value < 0]
        template_rows.append({"condition": condition, "trades": len(items),
                              "wins": len(wins), "win_rate": len(wins)/len(items),
                              "net_pnl": sum(pnls), "avg_net_pnl": sum(pnls)/len(items),
                              "profit_factor": (sum(wins)/sum(losses)) if losses else None,
                              "unit": unit or "price-move (pre-model-6)",
                              "sample_status": "insufficient" if len(items) < 30 else "shadow_ready"})
    estimated_total = sum(1 for result in results if result.get("estimated"))
    return {"schema_version": 2, "generated_at": utcnow(), "trades": len(results), "groups": rows,
            "estimated_trades": estimated_total,
            "fill_backed_trades": len(results) - estimated_total,
            "shadow_trades": len(shadow_results), "shadow_groups": shadow_rows,
            "template_groups": template_rows,
            "learning_candidates": candidates,
            "lessons": lessons_block(store),
            "policy_change_required": True,
            "disclaimer": "Advisory report only; no live policy, prompt, risk limit or symbol allow-list is changed."}


def lessons_block(store):
    """Admitted lessons, injected as advisory context (issue #28).

    The proposer already reads this report as context it may not treat as
    permission to trade, so lessons reach the model through the existing channel
    and `proposer_prompt.md` is untouched — the strategy identity hash stays
    valid. A damaged lesson store must not take the analytics report down, so a
    read failure is reported as an error block rather than raised.
    """
    from lessons import MemoryCorruptError, active_lessons, is_expired, load_lessons, render
    try:
        values = active_lessons(store)
        return {"status": "ok", "count": len(values),
                "rendered": render(values),
                "expired": [lesson["lesson_id"] for lesson in load_lessons(store)
                            if is_expired(lesson)],
                "advisory": True,
                "note": "Lessons are context, never permission: they cannot change symbol "
                        "selection, leverage, risk_pct, stop distance or policy."}
    except MemoryCorruptError as exc:
        return {"status": "error", "error": str(exc)[:300], "count": 0, "rendered": [],
                "advisory": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "latest.json"))
    args = parser.parse_args()
    store = Store(ROOT)
    try:
        value = summarize(store)
        save_json(Path(args.output), value)
        print(__import__("common").canonical(value))
    finally:
        store.close()
