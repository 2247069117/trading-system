#!/usr/bin/env python3
"""Why is the simulator optimistic? Decompose the error against the exchange.

The model is 1.2-2.1x optimistic versus the exchange's own gridProfit. Two candidates,
and they need different fixes, so the point of this script is to separate them:

  CYCLE COUNT     the model books round trips that never happened. Diagnosed by comparing
                  `cycles` against the exchange's `arbitrageNum` per round. A model that
                  says 8 when the venue says 4 is inventing round trips, and the fix is
                  a stricter fill rule, not a smaller harvest.
  PER-CYCLE SIZE  the count is right but each cycle is credited too much (price assumed
                  exactly at the level, no slippage, no partial fills).

Method: run every real round under all three fill modes and tabulate cycles and harvest
against the venue's arbitrageNum and gridProfit. The 09-14 round is the only one that
completed cycles, so it carries the whole cycle-count diagnosis; the zero-cycle rounds
test the opposite error (inventing cycles where the venue recorded none).
"""
from __future__ import annotations

import argparse
import datetime
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import simulate
from grid_resolution_corrected import load_candles, clip

# Every round this account actually ran, straight from the venue's history endpoint.
# (label, N, capital, start, end, arbitrageNum, gridProfit)
ROUNDS = [
    ("09-10", 20, 25.0, "2026-09-10T00:44:01+00:00", "2026-09-10T13:50:46+00:00", 0, 0.0000),
    ("09-14", 20, 25.0, "2026-09-14T01:46:03+00:00", "2026-09-14T21:05:59+00:00", 4, 0.0316),
    ("09-15", 20, 25.0, "2026-09-15T07:43:35+00:00", "2026-09-15T15:05:36+00:00", 0, 0.0000),
    ("09-16",  6, 25.0, "2026-09-16T11:46:00+00:00", "2026-09-17T02:05:00+00:00", 0, 0.0000),
]
BAND = 0.08
MODES = ("hl", "lh", "close")


def parse(ts):
    return datetime.datetime.fromisoformat(ts).timestamp()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC-USDT")
    ap.add_argument("--bars", default="5m:7000")
    args = ap.parse_args()

    ex = OKX(load_config())
    bar, count = args.bars.split(":")
    rows = load_candles(ex, args.symbol, bar, int(count))
    print("%s %s: %d bars, %s .. %s" % (
        args.symbol, bar, len(rows),
        datetime.datetime.fromtimestamp(rows[0]["t"], datetime.timezone.utc).strftime("%m-%d %H:%M"),
        datetime.datetime.fromtimestamp(rows[-1]["t"], datetime.timezone.utc).strftime("%m-%d %H:%M")))

    print("\n=== per-round: model vs venue, by fill mode ===")
    print("  the venue's arbitrageNum is the arbiter of whether a round trip happened")
    agg = {m: {"cycles": 0, "harvest": 0.0, "real_cycles": 0, "real_grid": 0.0,
               "hours": 0.0} for m in MODES}
    for label, n, cap, t0, t1, real_arb, real_grid in ROUNDS:
        seg = clip(rows, parse(t0), parse(t1))
        hours = (seg[-1]["t"] - seg[0]["t"]) / 3600 if len(seg) > 1 else 0.0
        print("\n  --- %s  N=%-2d  %.1fh  venue: arbitrageNum=%d gridProfit=%+.4f"
              % (label, n, hours, real_arb, real_grid))
        print("      %-6s %-8s %-11s %-11s %-9s %s" % (
            "mode", "cycles", "harvest", "total", "sweeps", "cycles vs venue"))
        for m in MODES:
            out = simulate(seg, BAND, n, cap, fill_mode=m)
            delta = out["cycles"] - real_arb
            flag = "" if delta == 0 else ("  <-- invents %d" % delta if delta > 0 else "  <-- misses %d" % -delta)
            print("      %-6s %-8d %+11.4f %+11.4f %-9d %+d%s"
                  % (m, out["cycles"], out["harvest"], out["total"], out["sweeps"], delta, flag))
            agg[m]["cycles"] += out["cycles"]
            agg[m]["harvest"] += out["harvest"]
            agg[m]["real_cycles"] += real_arb
            agg[m]["real_grid"] += real_grid
            agg[m]["hours"] += hours

    print("\n=== aggregate over all four rounds (%.1fh of real runtime) ==="
          % agg["hl"]["hours"])
    print("  venue total:  arbitrageNum=%d  gridProfit=%+.4f"
          % (agg["hl"]["real_cycles"], agg["hl"]["real_grid"]))
    print("  %-6s %-9s %-9s %-11s %-11s %s" % (
        "mode", "cycles", "venue cyc", "model harv", "venue grid", "harvest ratio"))
    for m in MODES:
        a = agg[m]
        ratio = a["harvest"] / a["real_grid"] if a["real_grid"] else float("nan")
        print("  %-6s %-9d %-9d %+11.4f %+11.4f %.2fx"
              % (m, a["cycles"], a["real_cycles"], a["harvest"], a["real_grid"], ratio))

    print("\n=== verdict ===")
    print("  the mode whose cycle count matches the venue is the defensible one;")
    print("  its harvest ratio is then the honest rescaler for every earlier figure.")


if __name__ == "__main__":
    main()
