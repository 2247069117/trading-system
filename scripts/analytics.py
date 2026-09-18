#!/usr/bin/env python3
"""Read-only trade performance summary; never changes production policy."""
import argparse
import math
from collections import defaultdict
from pathlib import Path

from common import ROOT, Store, save_json, utcnow


def summarize(store):
    results = store.all("trade_result")
    shadow_results = store.all("shadow_result")
    groups = defaultdict(list)
    for result in results:
        groups[(result.get("symbol"), result.get("direction"), result.get("strategy_hash"))].append(result)
    rows = []
    for (symbol, direction, strategy_hash), items in sorted(groups.items()):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        losses = [abs(value) for value in pnls if value < 0]
        net_pnl = sum(pnls)
        profit_factor = sum(wins) / sum(losses) if losses else (math.inf if wins else 0.0)
        estimated = sum(1 for item in items if item.get("estimated"))
        rows.append({"symbol": symbol, "direction": direction, "strategy_hash": strategy_hash,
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
        # would recreate the very defect this reporting path was fixed for.
        shadow_groups[(result.get("symbol"), result.get("direction"), result.get("strategy_hash"),
                       result.get("simulation_version"), result.get("unit"))].append(result)
    shadow_rows = []
    for (symbol, direction, strategy_hash, model, unit), items in sorted(
            shadow_groups.items(), key=lambda pair: tuple(str(v) for v in pair[0])):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        # Replay outcomes are in R (a multiple of what each trade risked); live results are
        # in USDT. They are grouped separately and never summed together. Records written
        # before model 6 carry no unit and hold price moves, which is stated explicitly
        # rather than being silently treated as R.
        shadow_rows.append({"symbol": symbol, "direction": direction, "strategy_hash": strategy_hash,
                            "trades": len(items), "wins": len(wins), "win_rate": len(wins)/len(items),
                            "net_pnl": sum(pnls), "avg_net_pnl": sum(pnls)/len(items),
                            "simulation_version": model,
                            "unit": unit or "price-move (pre-model-6)",
                            "sample_status": "insufficient" if len(items) < 30 else "shadow_ready"})
    estimated_total = sum(1 for result in results if result.get("estimated"))
    return {"schema_version": 2, "generated_at": utcnow(), "trades": len(results), "groups": rows,
            "estimated_trades": estimated_total,
            "fill_backed_trades": len(results) - estimated_total,
            "shadow_trades": len(shadow_results), "shadow_groups": shadow_rows,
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
