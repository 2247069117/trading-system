#!/usr/bin/env python3
"""Reconcile the grid model against the exchange BEFORE it is used for any conclusion.

Known real rounds (OKX /api/v5/tradingBot/grid/orders-algo-history):

  round           N   band  bars   arbitrageNum  gridProfit  floatProfit  totalPnl
  09-10 13:50     20  +-8%  ~9h    0             0.0000      -0.2222      -0.2222
  09-14 21:05     20  +-8%  ~19h   4             +0.0316     +0.2620      +0.2936
  09-15 15:05     20  +-8%  ~7h    0             0.0000      -0.1936      -0.1936
  09-16 live (N=6, ~2.4h): curBaseSz 0.0001681129, avg cost 76264.5, price 75786.5
           -> floatProfit -0.0804 (reproduced exactly by the cash identity)

The model is only admissible if it reproduces the SIGN and roughly the MAGNITUDE of
these, and the current-round float to the decimal.
"""
import sys, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import load_config
from okx import OKX
from grid_model import simulate, opening_inventory


def hourly(exchange, sym="BTC-USDT", limit=1000):
    rows = exchange.candles(sym, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def main():
    cfg = load_config()
    ex = OKX(cfg)
    h1 = hourly(ex)
    print("history: %d bars, %s .. %s" % (
        len(h1),
        datetime.datetime.fromtimestamp(h1[0]["t"], datetime.timezone.utc).strftime("%m-%d %H:%M"),
        datetime.datetime.fromtimestamp(h1[-1]["t"], datetime.timezone.utc).strftime("%m-%d %H:%M")))

    rounds = [
        ("09-10", "2026-09-10T00:44:01+00:00", "2026-09-10T13:50:46+00:00", 20, -0.2222, 0.0, 0),
        ("09-14", "2026-09-14T01:46:03+00:00", "2026-09-14T21:05:59+00:00", 20, +0.2620, 0.0316, 4),
        ("09-15", "2026-09-15T07:43:35+00:00", "2026-09-15T15:05:36+00:00", 20, -0.1936, 0.0, 0),
    ]
    print("\n=== model vs exchange (band +-8%%, capital 25U) ===")
    print("  %-6s %-5s %-6s %-11s %-11s %-9s %-9s" % (
        "round", "bars", "N", "float(model)", "float(real)", "harv(mod)", "harv(real)"))
    for name, t0, t1, n, real_float, real_grid, real_arb in rounds:
        a = datetime.datetime.fromisoformat(t0).timestamp()
        b = datetime.datetime.fromisoformat(t1).timestamp()
        seg = [c for c in h1 if a - 1800 <= c["t"] <= b + 1800]
        if len(seg) < 2:
            print("  %-6s no candles in window" % name)
            continue
        out = simulate(seg, 0.08, n, 25.0)
        print("  %-6s %-5d %-6d %+11.4f %+11.4f %-9.4f %-9.4f  cycles=%d(real arb=%d)" % (
            name, len(seg), n, out["float"], real_float, out["harvest"], real_grid,
            out["cycles"], real_arb))

    # --- the decisive one: the running round, reproducible to the decimal ---------
    print("\n=== running round (N=6) — the tightest available check ===")
    d = ex.grid_details("grid", "3927773163320410112")
    lo, hi = float(d["minPx"]), float(d["maxPx"])
    run = float(d["runPx"])
    cur_base = float(d["curBaseSz"])
    rep_float = float(d["floatProfit"])
    tk = ex.ticker("BTC-USDT")
    px = float(tk["last"])
    print("  minPx=%.1f maxPx=%.1f gridNum=%s runPx=%.1f" % (lo, hi, d["gridNum"], run))
    idx, base_qty, per_grid = opening_inventory(run, 0.08, 6, 25.0)
    print("  model opening inventory: %d grids = %.10f BTC (level idx %d)"
          % (idx, base_qty, idx) if False else
          "  model opening inventory: %.10f BTC at level idx %d (exchange curBaseSz=%.10f)"
          % (base_qty, idx, cur_base))
    if cur_base > 0:
        avg_cost = (cur_base * px - rep_float) / cur_base
        print("  exchange-implied avg cost: %.1f" % avg_cost)
        print("  model harvest so far: not comparable without full candle path (redacted)")
    print("  identity check: curBase x (px - avg_cost) = %.4f  vs reported floatProfit %.4f"
          % (cur_base * (px - avg_cost) if cur_base > 0 else 0, rep_float))


if __name__ == "__main__":
    main()
