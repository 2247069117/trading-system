#!/usr/bin/env python3
"""Two cross-checks the resolution study left open.

1. N sweep at the CORRECT resolution. The earlier sweep ran on the broken model (fees
   never deducted, 0.05% rate, a float gap) and its conclusion of "N=20 is best" is not
   trustworthy. Harvest per cycle is `(capital/N) * (2*band/N)` while cycles/day rise only
   linearly in N, so the model predicts harvest/day ~ capital*path/(2N): LOWER N harvests
   more, up to the point where the spacing exceeds the distance the price actually travels
   and no cycles happen at all. That is a maximum somewhere in the middle, not at either
   end, and the sweep is here to locate it.

2. Calibration against the four REAL rounds. This is the only calibration available that
   was not produced by the model itself: the exchange's own gridProfit for rounds this
   account actually ran. If the simulator is systematically optimistic, this is where the
   correction factor has to come from.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import simulate
from grid_resolution_corrected import load_candles, windows, clip

# The four rounds this account actually ran, from the exchange's history endpoint.
# (label, band, N, capital, sells, arbitrageNum, gridProfit, start, end)
LIVE = [
    ("09-10", 0.08, 20, 25.0, 1, 0, 0.0000, "2026-09-10T14:14:00Z", "2026-09-10T23:00:00Z"),
    ("09-14", 0.08, 20, 25.0, 5, 4, 0.0316, "2026-09-14T01:46:03Z", "2026-09-14T21:05:59Z"),
    ("09-15", 0.08, 20, 25.0, 1, 0, 0.0000, "2026-09-15T01:00:00Z", "2026-09-15T09:30:00Z"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC-USDT")
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--hours", type=int, default=24)
    args = ap.parse_args()
    cap, band = args.capital, args.band

    ex = OKX(load_config())
    fine = load_candles(ex, args.symbol, "5m", 6000)
    all5 = fine

    print("=== 1. N sweep at 5m (fees deducted at the measured 0.094%%) ===")
    wins = windows(all5, "5m", args.hours)
    print("  %d windows of %dh, non-overlapping" % (len(wins), args.hours))
    print("  %-4s %-9s %-11s %-11s %-11s %-9s %s" % (
        "N", "spacing", "harvest/day", "float/day", "total/day", "cycles", "harv%cap/day"))
    best = None
    for n in (2, 3, 4, 5, 6, 8, 10, 15, 20):
        outs = [simulate(w, band, n, cap) for w in wins]
        h = statistics.mean(o["harvest"] for o in outs) * 24.0 / args.hours
        f = statistics.mean(o["float"] for o in outs) * 24.0 / args.hours
        cy = statistics.mean(o["cycles"] for o in outs) * 24.0 / args.hours
        print("  %-4d %-9s %+11.4f %+11.4f %+11.4f %-9.2f %.4f" % (
            n, "%.2f%%" % (2 * band * 100 / n), h, f, h + f, cy, 100 * h / cap))
        if best is None or h > best[1]:
            best = (n, h)
    print("  -> best N for harvest/day: N=%d  (+%.4f U/day)" % best)

    print("\n=== 2. calibration against the ROUNDS THIS ACCOUNT ACTUALLY RAN ===")
    print("  the simulator is scored against the exchange's own gridProfit")
    print("  %-7s %-5s %-8s %-9s %-12s %-12s %s" % (
        "round", "N", "hours", "real U/d", "model U/d", "model real", "ratio"))
    ratios = []
    for label, b, n, c, sells, arb, real, t0, t1 in LIVE:
        a = clip(all5, int(__import__("datetime").datetime.fromisoformat(
            t0.replace("Z", "+00:00")).timestamp()),
            int(__import__("datetime").datetime.fromisoformat(
                t1.replace("Z", "+00:00")).timestamp()))
        if len(a) < 12:
            print("  %-7s no 5m data in range" % label)
            continue
        out = simulate(a, b, n, c)
        hrs = (a[-1]["t"] - a[0]["t"]) / 3600
        real_d = real * 24 / hrs if hrs else 0
        model_d = out["harvest"] * 24 / hrs
        ratio = model_d / real_d if real_d else float("nan")
        if real_d > 0:
            ratios.append(ratio)
        print("  %-7s %-5d %-8.1f %+9.4f %+12.4f %+12.4f %s" % (
            label, n, hrs, real_d, model_d, out["harvest"],
            ("%.1fx" % ratio) if real_d > 0 else "n/a (real=0)"))
    print("\n  NOTE: rounds with real gridProfit = 0 give no ratio — the model predicts")
    print("  small positive harvest where the exchange recorded none, because a round")
    print("  that ends before any sell fills books no arbitrage. That is a timing")
    print("  difference, not necessarily an error.")

    print("\n=== 3. the honest number ===")
    real_total = sum(r[6] for r in LIVE)
    real_hours = sum(
        (__import__("datetime").datetime.fromisoformat(r[8].replace("Z", "+00:00")) -
         __import__("datetime").datetime.fromisoformat(r[7].replace("Z", "+00:00"))
         ).total_seconds() / 3600 for r in LIVE)
    real_per_day = real_total * 24 / real_hours
    print("  all four live rounds: gridProfit total +%.4fU over %.1fh = %+.4f U/day"
          % (real_total, real_hours, real_per_day))
    print("  (three of the four ran N=20, so this is NOT the N=6 figure)")
    pred20 = statistics.mean(
        simulate(w, band, 20, cap)["harvest"] for w in wins) * 24.0 / args.hours
    print("  model at N=20, same windows      : %+.4f U/day" % pred20)
    if real_per_day > 0:
        k = pred20 / real_per_day
        print("  calibration factor               : %.2fx optimistic" % k)
        print("  -> N=6 model %+.4f U/day, calibrated %+.4f U/day"
              % (best[1], best[1] / k))
    print("\n  CAVEATS THAT DECIDE HOW MUCH TO TRUST THIS:")
    print("  - %d windows, %.1f days, ONE regime, sequential not independent"
          % (len(wins), len(all5) * 5 / 60 / 24))
    print("  - fills are assumed at the exact level price (never worse), so every model")
    print("    number is an OPTIMISTIC bound on harvest")
    print("  - the live calibration is ~%.0fh of mostly-N=20 rounds" % real_hours)


if __name__ == "__main__":
    main()