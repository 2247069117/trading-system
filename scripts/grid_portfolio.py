#!/usr/bin/env python3
"""Multi-symbol parallel grids: do n grids diversify, or amplify the same bet?

The scan ranked symbols by `path/|net|`, and that ranking only half-survived a split-half
test (Spearman 0.469), so selecting ONE symbol on it is selecting on noise. This module
asks the question that can survive: if grids run on several symbols AT ONCE, what happens
to the return, the risk, and the number of EFFECTIVE independent bets?

The two P&L components must be separated, because they diversify differently:

  harvest  direction-free, driven by path length  -> potentially diversifying
  float    driven by the market's net move        -> one shared beta; cannot diversify

Capital is reported both ways because the two answer different questions:
  fixed_per_grid  each grid keeps its own capital -> absolute exposure grows with n
  fixed_total     the same capital is split       -> same expectancy, lower variance
                                                     (the only fair comparison)

Windows: all symbols share the same calendar windows, so the window count is NOT the
sample count of independent observations — cross-symbol correlation is measured on it.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import path_stats, segments, simulate

DEFAULT_SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "DOGE-USDT",
                   "ADA-USDT", "AVAX-USDT", "LINK-USDT", "DOT-USDT", "LTC-USDT",
                   "BCH-USDT", "TRX-USDT")


def hourly(ex, sym, limit=1000):
    rows = ex.candles(sym, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def per_segment(ex, sym, band, n, capital, limit=1000, width=24):
    """Segment results keyed by the segment's START timestamp, so symbols can be aligned
    by calendar window instead of by list position."""
    out = {}
    for seg in segments(hourly(ex, sym, limit), width):
        st = path_stats(seg)
        r = simulate(seg, band, n, capital)
        out[seg[0]["t"]] = {"harvest": r["harvest"], "float": r["float"],
                            "total": r["total"], "cycles": r["cycles"],
                            "path": st["path"], "net_signed":
                                (seg[-1]["c"] - seg[0]["o"]) / seg[0]["o"] * 100,
                            "escaped": r["escaped"]}
    return out


def pearson(a, b):
    ma, mb = statistics.mean(a), statistics.mean(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    da = sum((x - ma) ** 2 for x in a) ** 0.5
    db = sum((y - mb) ** 2 for y in b) ** 0.5
    return num / (da * db) if da and db else 0.0


def avg_pairwise(matrix, syms):
    vals = [matrix[i][j] for i in range(len(syms)) for j in range(i + 1, len(syms))]
    return statistics.mean(vals) if vals else 0.0


def effective_bets(n, rho):
    """n / (1 + (n-1) rho): the equally-weighted portfolio's effective independent count."""
    return n / (1 + (n - 1) * rho) if n else 0.0


def window_series(data, syms, keys, field="total", capital=25.0):
    return [sum(data[s][k][field] for s in syms) * capital / 25.0 for k in keys]


def summarize(vals, per_window_capital):
    sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
    cum, peak, mdd = 0.0, 0.0, 0.0
    for v in vals:
        cum += v
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    return {"mean": statistics.mean(vals), "sd": sd,
            "min": min(vals), "max": max(vals),
            "pos": sum(1 for v in vals if v > 0) / len(vals) * 100,
            "snr": statistics.mean(vals) / sd if sd else 0.0,
            "total": sum(vals), "mdd": mdd}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--hours", type=int, default=1000)
    ap.add_argument("--capital", type=float, default=25.0,
                    help="capital per grid when n grids run (fixed-per-grid case)")
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6, help="grid count N within each grid")
    ap.add_argument("--random-subsets", type=int, default=200,
                    help="how many random symbol subsets to average over")
    args = ap.parse_args()
    band, N, cap = args.band, args.n, args.capital

    ex = OKX(load_config())
    data, loaded = {}, []
    for sym in [s.strip() for s in args.symbols.split(",") if s.strip()]:
        try:
            data[sym] = per_segment(ex, sym, band, N, cap, args.hours)
            loaded.append(sym)
        except Exception as exc:
            print("skip %s: %s" % (sym, str(exc)[:50]))
    keys = sorted(set.intersection(*[set(data[s]) for s in loaded]))
    print("loaded %d symbols, %d COMMON calendar windows (%s .. )" % (
        len(loaded), len(keys), keys[0]))
    print("geometry: band=%+.0f%%  N=%d  %.0fU per grid" % (band * 100, N, cap))

    H = {s: [data[s][k]["harvest"] for k in keys] for s in loaded}
    F = {s: [data[s][k]["float"] for k in keys] for s in loaded}
    T = {s: [data[s][k]["total"] for k in keys] for s in loaded}
    NM = {s: [data[s][k]["net_signed"] for k in keys] for s in loaded}

    # --- 1. correlation structure -------------------------------------------
    print("\n=== correlation across symbols (n=%d windows) ===" % len(keys))
    for label, D in (("total", T), ("harvest", H), ("float", F), ("net move", NM)):
        M = [[pearson(D[a], D[b]) for b in loaded] for a in loaded]
        rho = avg_pairwise(M, loaded)
        print("  %-10s avg pairwise r = %+.3f   (effective bets at n=%d: %.1f)"
              % (label, rho, len(loaded), effective_bets(len(loaded), rho)))
    print("\n  interpretation: harvest is direction-free, float is one shared market beta.")

    # --- 2. portfolio comparison across n ------------------------------------
    print("\n=== portfolio of n grids, TOTAL CAPITAL HELD FIXED at %.0fU ===" % cap)
    print("  (each grid gets %.0fU/n, so this is the fair 'diversify' comparison)" % cap)
    print("  %-6s %-10s %-10s %-10s %-9s %-9s %s" % (
        "n", "mean/win", "stdev", "min/win", "pos%", "mean/sd", "tot/MDD"))
    rng = __import__("random")
    rng.seed(20260916)
    for n in (1, 2, 3, 4, 6, 12):
        if n > len(loaded):
            continue
        if n == 1:
            sets = [[s] for s in loaded]
        elif n == len(loaded):
            sets = [loaded]
        else:
            seen, sets = set(), []
            for _ in range(args.random_subsets):
                pick = tuple(sorted(rng.sample(loaded, n)))
                if pick not in seen:
                    seen.add(pick)
                    sets.append(list(pick))
        rows = []
        for syms in sets:
            vals = window_series(data, syms, keys, "total", cap)
            rows.append(summarize(vals, cap / n))
        agg = {k: statistics.mean(r[k] for r in rows)
               for k in ("mean", "sd", "min", "pos", "snr", "total", "mdd")}
        print("  %-6d %+10.4f %-10.4f %+10.4f %-9.0f %-9.2f %+.3f/%.3f" % (
            n, agg["mean"], agg["sd"], agg["min"], agg["pos"], agg["snr"],
            agg["total"], agg["mdd"]))
    print("  suffix: tot = sum over windows, MDD = worst cumulative drawdown")

    # --- 3. the same, with each grid keeping its own capital -----------------
    print("\n=== portfolio of n grids, EACH GRID KEEPS %.0fU (exposure grows with n) ===" % cap)
    print("  %-6s %-10s %-10s %-10s %-9s %-9s %s" % (
        "n", "mean/win", "stdev", "min/win", "pos%", "mean/sd", "tot/MDD"))
    for n in (1, 2, 3, 4, 6):
        if n > len(loaded):
            continue
        syms = loaded[:n]
        vals = window_series(data, syms, keys, "total", cap * n)
        s = summarize(vals, cap)
        print("  %-6d %+10.4f %-10.4f %+10.4f %-9.0f %-9.2f %+.3f/%.3f" % (
            n, s["mean"], s["sd"], s["min"], s["pos"], s["snr"], s["total"], s["mdd"]))

    # --- 4. where the variance comes from ------------------------------------
    print("\n=== variance decomposition (n=all %d, total capital %.0fU) ===" % (len(loaded), cap))
    hv = window_series(data, loaded, keys, "harvest", cap)
    fv = window_series(data, loaded, keys, "float", cap)
    tv = [a + b for a, b in zip(hv, fv)]
    print("  harvest : mean %+.4f  sd %.4f" % (statistics.mean(hv), statistics.stdev(hv)))
    print("  float   : mean %+.4f  sd %.4f" % (statistics.mean(fv), statistics.stdev(fv)))
    print("  total   : mean %+.4f  sd %.4f" % (statistics.mean(tv), statistics.stdev(tv)))
    print("  corr(harvest, float) = %+.3f" % pearson(hv, fv))
    print("  harvest share of total variance: %.0f%%" % (
        100 * statistics.stdev(hv) ** 2 / statistics.stdev(tv) ** 2
        if statistics.stdev(tv) else 0))
    acct = 130.0
    print("\n  account context: equity ~%.0fU; n grids at %.0fU = %.0fU (%.0f%% of equity)"
          % (acct, cap, cap * len(loaded), 100 * cap * len(loaded) / acct))
    print("  v2 margin is accounted separately (grid margin does not consume max_margin_pct)")


if __name__ == "__main__":
    main()
