#!/usr/bin/env python3
"""How could this grid actually make money? Test the three candidate routes.

Diagnosis so far (all measured, all disappoint the optimist): the spot grid earns
`harvest` from oscillation but carries `capital/2` of long exposure, and on BTC the two
nearly cancel: harvest +0.0702 vs float -0.0889 per episode -> -0.0187. Four successive
corrections each made it worse. So the question is no longer "which parameters" but
"which STRUCTURE". Three routes, each with a mechanism that can be measured:

  R1  contract_grid, direction=neutral   the exchange's own market-neutral grid: it
                                         shorts above and longs below instead of holding
                                         a base, so there is no directional inventory at
                                         all. Cost: funding, paid on the notional.
  R2  spot grid + a short hedge leg       the same idea built by hand; measurable cost is
                                         the funding rate on the hedge notional.
  R3  larger spacing (fewer, wider grids) harvest per cycle scales with spacing, and the
                                         fee per cycle is fixed, so the ratio improves —
                                         but the space between cycles lengthens too.

Each route is scored on the same statistic: expected U per day and mean/sd, with the fee
model measured from this account (0.094%/fill) rather than assumed.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import path_stats, simulate

REFS = ("BTC-USDT", "ETH-USDT")


def hourly(ex, inst, limit=1400):
    rows = ex.candles(inst, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC-USDT")
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--hours", type=int, default=8)
    ap.add_argument("--limit", type=int, default=1000)
    args = ap.parse_args()
    cap, band, N = args.capital, args.band, args.n

    ex = OKX(load_config())
    rows = hourly(ex, args.symbol, args.limit)
    wins = [rows[i:i + args.hours] for i in range(0, len(rows) - args.hours, args.hours)]
    print("symbol=%s  %d windows of %dh  (non-overlapping)" % (args.symbol, len(wins), args.hours))

    # --- funding, for the hedge variants -------------------------------------
    try:
        rate = float(ex.funding("BTC-USDT-SWAP")["fundingRate"])
    except Exception:
        rate = 0.0
    print("current funding rate %.6f%% per 8h  -> %.4f%%/day on the hedged notional"
          % (rate * 100, rate * 3 * 100))
    print("NOTE: funding flips sign; the long-term mean matters, not today's print.\n")

    # --- R1/R2: what remains once the directional inventory is neutralised ----
    print("=== route 1+2: neutralise the base exposure ===")
    print("  %-12s %-11s %-11s %-11s %-11s %s" % (
        "variant", "harvest", "float", "total", "hedge cost", "net"))
    base = [simulate(w, band, N, cap) for w in wins]
    h = statistics.mean(o["harvest"] for o in base)
    f = statistics.mean(o["float"] for o in base)
    t = statistics.mean(o["total"] for o in base)
    expo = statistics.mean(o["base_qty"] * w[0]["o"] for o, w in zip(base, wins))
    hours = statistics.mean(len(w) for w in wins)
    per_day = 24.0 / hours
    print("  %-12s %+11.4f %+11.4f %+11.4f %-11s %+.4f" % (
        "spot (live)", h, f, t, "—", t))
    hc = expo * abs(rate) * 3 * hours / 24
    print("  %-12s %+11.4f %+11.4f %+11.4f %+11.4f %+.4f" % (
        "spot+hedge", h, f, t, -hc, h - hc))
    print("      (hedge cost = base exposure %.2fU x funding x hours; float is neutralised"
          % expo)
    print("       so `float` is shown for reference only and must NOT be added)")
    print()
    print("  scale to a day: spot %+.4f U/day   spot+hedge %+.4f U/day"
          % (t * per_day, (h - hc) * per_day))

    # --- R3: spacing sweep on the same windows -------------------------------
    print("\n=== route 3: spacing (band fixed, N varied) ===")
    print("  %-4s %-9s %-11s %-11s %-11s %-9s %s" % (
        "N", "spacing", "harvest", "float", "total", "cycles", "harv/cap%"))
    for n in (2, 3, 4, 6, 10, 20):
        outs = [simulate(w, band, n, cap) for w in wins]
        hh = statistics.mean(o["harvest"] for o in outs)
        ff = statistics.mean(o["float"] for o in outs)
        cy = statistics.mean(o["cycles"] for o in outs)
        print("  %-4d %-9s %+11.4f %+11.4f %+11.4f %-9.2f %.4f" % (
            n, "%.2f%%" % (2 * band * 100 / n), hh, ff, hh + ff, cy, hh / cap * 100))
    print("\n  wider spacing raises harvest PER CYCLE but needs a bigger move to cycle;")
    print("  read `cycles` next to `harvest` — the product is what pays.")

    # --- R3b: band sweep at a fixed N ---------------------------------------
    print("\n=== route 3b: band sweep at fixed N=%d ===" % N)
    print("  %-9s %-11s %-11s %-11s %-9s %s" % (
        "band", "harvest", "float", "total", "esc%", "cycles"))
    for b in (0.02, 0.03, 0.05, 0.08, 0.12):
        outs = [simulate(w, b, N, cap) for w in wins]
        hh = statistics.mean(o["harvest"] for o in outs)
        ff = statistics.mean(o["float"] for o in outs)
        es = 100 * sum(1 for o in outs if o["escaped"]) / len(outs)
        cy = statistics.mean(o["cycles"] for o in outs)
        print("  %-9s %+11.4f %+11.4f %+11.4f %-9.0f %.2f" % (
            "+-%.0f%%" % (b * 100), hh, ff, hh + ff, es, cy))


if __name__ == "__main__":
    main()
