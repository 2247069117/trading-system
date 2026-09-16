#!/usr/bin/env python3
"""Bar-resolution test: does a 1h backtest overstate what a grid actually harvests?

An honest grid claim has to be the LOWER bound, because the loss mechanism (buying into a
selloff, holding inventory) is certain while the gain mechanism (a retraced round trip) is
inferred from bar extremes. A 1h bar's H/L says a level was touched; it cannot say whether
the price came back inside that bar, so coarse bars can only overstate how many levels a
grid would have worked.

This runs the SAME segments at several resolutions (1m / 5m / 15m / 1h) and reports whether
the result is stable. If finer bars are materially worse, every earlier 1h study is an
upper bound and must be reported as one.

Also reports the tick-rounded bound from `grid_model.simulate`: the observed path length
divided by the adjacent spacing, i.e. how many level-crossings the excursion COULD have
paid for — a ceiling that no resolution can exceed.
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

BARS = ("1m", "5m", "15m", "1H")


def fetch(ex, inst, bar, limit=1000):
    rows = ex.candles(inst, bar, limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def to_windows(rows, minutes, window_minutes):
    """Non-overlapping windows of the requested duration."""
    width = max(2, window_minutes // minutes)
    return [rows[i:i + width] for i in range(0, len(rows) - width, width)]


def clip_to(rows, t_start, t_end):
    return [r for r in rows if t_start <= r["t"] <= t_end]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC-USDT")
    ap.add_argument("--hours", type=int, default=8, help="window length to compare")
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6)
    args = ap.parse_args()
    cap, band, N = args.capital, args.band, args.n

    ex = OKX(load_config())
    print("symbol=%s  window=%dh  band=%+.0f%%  N=%d  %.0fU"
          % (args.symbol, args.hours, band * 100, N, cap))
    print("fee per fill = %.4f%% (measured from this account's own fills)\n"
          % (0.00094 * 100))

    print("  %-5s %-7s %-9s %-11s %-11s %-11s %-9s %s" % (
        "bar", "windows", "span(h)", "harvest", "float", "total", "cycles", "path%"))
    per_bar = {}
    for bar in BARS:
        minutes = {"1m": 1, "5m": 5, "15m": 15, "1H": 60}[bar]
        try:
            rows = fetch(ex, args.symbol, bar, 1000)
        except Exception as exc:
            print("  %-5s fetch failed: %s" % (bar, str(exc)[:50]))
            continue
        wins = to_windows(rows, minutes, args.hours * 60)
        if len(wins) < 3:
            print("  %-5s only %d windows (span %.1fh) — skipped"
                  % (bar, len(wins), len(rows) * minutes / 60))
            continue
        outs = [simulate(w, band, N, cap) for w in wins]
        sts = [path_stats(w) for w in wins]
        agg = {k: statistics.mean(o[k] for o in outs)
               for k in ("harvest", "float", "total", "cycles")}
        per_bar[bar] = agg
        print("  %-5s %-7d %-9.1f %+11.4f %+11.4f %+11.4f %-9.2f %.2f" % (
            bar, len(wins), len(rows) * minutes / 60, agg["harvest"], agg["float"],
            agg["total"], agg["cycles"], statistics.median(s["path"] for s in sts)))

    if len(per_bar) >= 2:
        finest = min(per_bar, key=lambda b: {"1m": 1, "5m": 5, "15m": 15, "1H": 60}[b])
        coarsest = max(per_bar, key=lambda b: {"1m": 1, "5m": 5, "15m": 15, "1H": 60}[b])
        print("\n=== resolution effect (finest=%s vs coarsest=%s) ===" % (finest, coarsest))
        for k in ("harvest", "float", "total", "cycles"):
            a, b = per_bar[finest][k], per_bar[coarsest][k]
            flip = "UPPER BOUND" if (b > a and k == "total") else ""
            print("  %-8s %+.4f -> %+.4f   delta %+.4f %s" % (k, a, b, b - a, flip))
        print("\n  A coarser bar reporting a BETTER total means the 1h studies were upper")
        print("  bounds on what a grid can harvest — report them as such.")

    # --- the ceiling: crossings the observed path could pay for --------------
    print("\n=== ceiling check (tick-rounded, resolution-independent) ===")
    rows = fetch(ex, args.symbol, "1H", 1000)
    wins = to_windows(rows, 60, args.hours * 60)
    if wins:
        outs = [simulate(w, band, N, cap) for w in wins]
        paths = [path_stats(w)["path"] for w in wins]
        adj = outs[0]["adj"]
        adj_pct = adj / wins[0][0]["o"] * 100
        ceiling = statistics.mean(paths) / adj_pct if adj_pct else 0
        per_grid = cap / N
        ceiling_u = statistics.mean(paths) / adj_pct * per_grid * (adj_pct / 100)
        print("  median path %.2f%% over %dh   adjacent spacing %.3f%% (%.1fU per grid)"
              % (statistics.median(paths), args.hours, adj_pct, per_grid))
        print("  crossings the path could pay for: %.1f  -> ceiling ~%+.3fU/window"
              % (ceiling, ceiling_u))
        print("  model harvest at that resolution : %+.3fU/window"
              % statistics.mean(o["harvest"] for o in outs))
        print("  achieved fraction: %.0f%% of the crossing ceiling"
              % (100 * statistics.mean(o["harvest"] for o in outs) / ceiling_u
                 if ceiling_u else 0))


if __name__ == "__main__":
    main()
