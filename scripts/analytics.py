#!/usr/bin/env python3
"""Read-only trade performance summary; never changes production policy."""
import argparse
from collections import defaultdict
from pathlib import Path

from common import ROOT, Store, save_json, utcnow


def summarize(store):
    results = store.all("trade_result")
    groups = defaultdict(list)
    for result in results:
        groups[(result.get("symbol"), result.get("direction"), result.get("strategy_hash"))].append(result)
    rows = []
    for (symbol, direction, strategy_hash), items in sorted(groups.items()):
        pnls = [float(item.get("net_pnl") or 0) for item in items]
        wins = [value for value in pnls if value > 0]
        rows.append({"symbol": symbol, "direction": direction, "strategy_hash": strategy_hash,
                     "trades": len(items), "wins": len(wins), "win_rate": len(wins)/len(items),
                     "net_pnl": sum(pnls), "avg_net_pnl": sum(pnls)/len(items),
                     "avg_mfe_pct": sum(float(item.get("mfe_pct") or 0) for item in items)/len(items),
                     "avg_mae_pct": sum(float(item.get("mae_pct") or 0) for item in items)/len(items),
                     "exit_reasons": {reason: sum(1 for item in items if item.get("exit_reason") == reason)
                                      for reason in sorted({item.get("exit_reason") for item in items})}})
    candidates = [{"type": "review_underperformer", "symbol": row["symbol"], "direction": row["direction"],
                   "strategy_hash": row["strategy_hash"], "basis": row}
                  for row in rows if row["trades"] >= 20 and row["net_pnl"] < 0]
    return {"schema_version": 2, "generated_at": utcnow(), "trades": len(results), "groups": rows,
            "learning_candidates": candidates,
            "policy_change_required": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=str(ROOT / "state" / "analytics" / "latest.json"))
    args = parser.parse_args()
    store = Store(ROOT)
    try:
        value = summarize(store)
        save_json(Path(args.output), value)
        print(value)
    finally:
        store.close()
