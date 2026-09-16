#!/usr/bin/env python3
"""Grid study with the REAL gate rules and the REAL market-level label.

An earlier version of this study classified each symbol independently with a 7-day slope
and got 17% choppy coverage. That is NOT the gate. The gate is:

  state/regime.json:  reference_symbols    = [BTC, ETH]
                      trend_lookback_hours = 24
                      label = max(labels, key=SEVERITY)   <- worst of the references

and the stored history (859 records, time-weighted) says choppy is **76%** of the time.
Any conclusion drawn from a 17% figure describes a filter that does not exist, so this
script recomputes the market label the way `regime.assess` does and replays episodes only
while it sits in `open_regimes`.
"""
from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import path_stats, simulate
from regime import SEVERITY

REFS = ("BTC-USDT", "ETH-USDT")
ATR_WINDOW_HOURS = 336
TREND_LOOKBACK_HOURS = 24
ATR_RANK_HIGH = 0.90
TREND_SLOPE_PCT = 0.02


def hourly(ex, inst, limit=1400):
    rows = ex.candles(inst, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def atr_series(rows, period=14):
    tr = [max(rows[i]["h"] - rows[i]["l"], abs(rows[i]["h"] - rows[i - 1]["c"]),
              abs(rows[i]["l"] - rows[i - 1]["c"])) for i in range(1, len(rows))]
    return [sum(tr[i - period:i]) / period for i in range(period, len(tr) + 1)]


def label_at(rows, idx):
    """`regime.classify` for one reference symbol at bar idx (None until warm)."""
    if idx < ATR_WINDOW_HOURS + 30:
        return None
    hist = rows[:idx + 1]
    a = atr_series(hist)
    if len(a) < ATR_WINDOW_HOURS + 1:
        return None
    window = a[-ATR_WINDOW_HOURS:]
    rank = sum(1 for v in window if v <= a[-1]) / len(window)
    closes = [r["c"] for r in hist]
    if len(closes) <= TREND_LOOKBACK_HOURS:
        return None
    base = closes[-1 - TREND_LOOKBACK_HOURS]
    slope = (closes[-1] - base) / base
    if rank >= ATR_RANK_HIGH:
        return "high_volatility"
    if abs(slope) >= TREND_SLOPE_PCT:
        return "trending"
    return "choppy"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--limit", type=int, default=1400)
    ap.add_argument("--trade-symbol", default="BTC-USDT")
    args = ap.parse_args()
    cap, band, N = args.capital, args.band, args.n

    ex = OKX(load_config())
    refs = {s: hourly(ex, s, args.limit) for s in REFS}
    trade = hourly(ex, args.trade_symbol, args.limit)

    common = set(r["t"] for r in trade)
    for s in REFS:
        common &= set(r["t"] for r in refs[s])
    common = sorted(common)
    print("aligned bars: %d" % len(common))

    idx_of = {s: {r["t"]: i for i, r in enumerate(refs[s])} for s in REFS}
    market = []
    for t in common:
        labs = [v for v in (label_at(refs[s], idx_of[s][t]) for s in REFS) if v]
        market.append(max(labs, key=lambda x: SEVERITY[x]) if labs else None)

    counts = Counter(x for x in market if x)
    tot = sum(counts.values())
    print("\n=== market label distribution (real rules: BTC+ETH worst-of, 24h slope) ===")
    for k, v in counts.most_common():
        print("  %-18s %5d bars  %.0f%%" % (k, v, 100 * v / tot))

    tmap = {r["t"]: i for i, r in enumerate(trade)}
    episodes = []
    i = 0
    while i < len(common):
        if market[i] != "choppy":
            i += 1
            continue
        start = i
        while i < len(common) and market[i] == "choppy":
            i += 1
        seg = [trade[tmap[t]] for t in common[start:i] if t in tmap]
        if len(seg) < 2:
            continue
        out = simulate(seg, band, N, cap)
        st = path_stats(seg)
        episodes.append({"hours": len(seg), **out, "path": st["path"],
                         "net": (seg[-1]["c"] - seg[0]["o"]) / seg[0]["o"] * 100})

    if not episodes:
        print("no runnable episodes")
        return
    hrs = [e["hours"] for e in episodes]
    tot_ = [e["total"] for e in episodes]
    har = [e["harvest"] for e in episodes]
    flo = [e["float"] for e in episodes]
    print("\n=== episodes under the REAL rules (%d episodes, trading %s) ==="
          % (len(episodes), args.trade_symbol))
    print("  episode length: median %.0fh  mean %.0fh  max %dh"
          % (statistics.median(hrs), statistics.mean(hrs), max(hrs)))
    mh, mf, mt = statistics.mean(har), statistics.mean(flo), statistics.mean(tot_)
    print("  %-18s %-11s %-11s %-11s" % ("", "harvest", "float", "total"))
    print("  %-18s %+11.4f %+11.4f %+11.4f" % ("mean/episode", mh, mf, mt))
    print("  %-18s %+11.4f %+11.4f %+11.4f"
          % ("mean HOUR", mh / statistics.mean(hrs), mf / statistics.mean(hrs),
             mt / statistics.mean(hrs)))
    sd = statistics.stdev(tot_) if len(tot_) > 1 else 0
    print("\n  total: mean %+.4f  sd %.4f  mean/sd %.2f  pos %.0f%%  min %+.4f  max %+.4f"
          % (mt, sd, mt / sd if sd else 0,
             100 * sum(1 for v in tot_ if v > 0) / len(tot_), min(tot_), max(tot_)))
    print("  cycles/episode median %.1f   escape %.0f%%   median |net| %.2f%%"
          % (statistics.median(e["cycles"] for e in episodes),
             100 * sum(1 for e in episodes if e["escaped"]) / len(episodes),
             statistics.median(abs(e["net"]) for e in episodes)))

    per_hour = [e["total"] / e["hours"] for e in episodes]
    per_day = statistics.mean(per_hour) * 24
    sd_day = (statistics.stdev(per_hour) * 24) if len(per_hour) > 1 else 0
    print("\n=== worth-it arithmetic (%.0fU grid) ===" % cap)
    print("  %+.4f U/24h = %+.3f%% of capital/day" % (per_day, per_day / cap * 100))
    print("  sd %.4f U/24h = %.3f%% of capital/day" % (sd_day, sd_day / cap * 100))
    print("  coverage %.0f%% of the time" % (100 * counts["choppy"] / tot))
    print("  on a 130U account: %+.2fU/day expected, %.2fU sd" % (per_day, sd_day))
    print("\n  CAVEAT: one market, one symbol -> episodes are SEQUENTIAL, not independent.")
    print("  The n above is episode count, not sample size.")


if __name__ == "__main__":
    main()
