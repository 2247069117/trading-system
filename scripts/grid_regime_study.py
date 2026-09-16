#!/usr/bin/env python3
"""Does the regime gate predict whether a grid window is profitable?

The grid already only opens in `choppy` (label == "not extreme AND |7d slope| small").
The question this answers is whether that gate SELECTS profitable windows, or whether it
is a filter with no predictive content — which would mean the fix is not "more filtering".

Method, all deterministic:
 1. Classify each symbol's 24h segment with the SAME rule `regime.classify` uses
    (ATR percentile rank vs a trailing window, and |slope| over the trend lookback),
    computed from the hourly candles directly so it needs no stored regime history.
 2. Compare grid P&L (harvest / float / total) across labels.
 3. Compare the ENTRY-side statistic (`path/|net|`) across labels, because that is the
    one a gate could in principle select on.
 4. Report how much of the time each label covers, and the required sample size for any
    difference to be readable — a label covering a minority of windows cannot be validated
    on a 41-window sample no matter how attractive its mean looks.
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

SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "DOGE-USDT", "ADA-USDT",
           "AVAX-USDT", "LINK-USDT", "DOT-USDT", "LTC-USDT", "BCH-USDT", "TRX-USDT")
ATR_WINDOW_HOURS = 336      # must match state/regime.json policy
TREND_LOOKBACK_HOURS = 168  # 7 days
ATR_RANK_HIGH = 0.90
TREND_SLOPE_PCT = 0.02


def atr_series(rows, period=14):
    tr = []
    for i, r in enumerate(rows):
        if not i:
            continue
        tr.append(max(r["h"] - r["l"], abs(r["h"] - rows[i - 1]["c"]),
                      abs(r["l"] - rows[i - 1]["c"])))
    return [sum(tr[i - period:i]) / period for i in range(period, len(tr) + 1)]


def classify_at(rows, idx):
    """The label `regime.classify` would produce for the bar at idx."""
    if idx < ATR_WINDOW_HOURS + 20:
        return None
    hist = rows[:idx + 1]
    a = atr_series(hist)
    if len(a) < ATR_WINDOW_HOURS + 1:
        return None
    window = a[-ATR_WINDOW_HOURS:]
    cur = a[-1]
    rank = sum(1 for v in window if v <= cur) / len(window)
    closes = [r["c"] for r in hist]
    if len(closes) <= TREND_LOOKBACK_HOURS:
        return None
    slope = (closes[-1] - closes[-1 - TREND_LOOKBACK_HOURS]) / closes[-1 - TREND_LOOKBACK_HOURS]
    if rank >= ATR_RANK_HIGH:
        return "high_volatility"
    if abs(slope) >= TREND_SLOPE_PCT:
        return "trending"
    return "choppy"


def hourly(ex, sym, limit=1200):
    rows = ex.candles(sym, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--limit", type=int, default=1200)
    args = ap.parse_args()
    cap, band, N = args.capital, args.band, args.n

    ex = OKX(load_config())
    buckets = {}
    rows_all = {}
    for sym in SYMBOLS:
        try:
            r = hourly(ex, sym, args.limit)
        except Exception as exc:
            print("skip %s: %s" % (sym, str(exc)[:40])); continue
        rows_all[sym] = r
    print("loaded %d symbols x %d bars" % (len(rows_all), len(next(iter(rows_all.values())))))

    for sym, r in rows_all.items():
        for i in range(0, len(r) - 24, 24):
            label = classify_at(r, i)
            if label is None:
                continue
            seg = r[i:i + 24]
            out = simulate(seg, band, N, cap)
            st = path_stats(seg)
            buckets.setdefault(label, []).append({
                "harvest": out["harvest"], "float": out["float"], "total": out["total"],
                "ratio": st["ratio"] or 0.0, "path": st["path"],
                "net_signed": (seg[-1]["c"] - seg[0]["o"]) / seg[0]["o"] * 100,
                "escaped": out["escaped"], "cycles": out["cycles"]})

    total_windows = sum(len(v) for v in buckets.values())
    print("\n=== grid P&L by the label the gate uses (%d windows, %d symbols) ==="
          % (total_windows, len(rows_all)))
    print("  %-17s %-7s %-8s %-10s %-10s %-10s %-9s %s" % (
        "label", "share", "windows", "harvest", "float", "total", "pos%", "path/|net|"))
    for label in ("choppy", "trending", "high_volatility"):
        b = buckets.get(label)
        if not b:
            continue
        def mean(k):
            return statistics.mean(x[k] for x in b)
        print("  %-17s %-7.0f%% %-8d %+10.4f %+10.4f %+10.4f %-9.0f %.2f" % (
            label, 100 * len(b) / total_windows, len(b),
            mean("harvest"), mean("float"), mean("total"),
            sum(1 for x in b if x["total"] > 0) / len(b) * 100,
            statistics.median(x["ratio"] for x in b)))

    # pooled over everything, for the comparison the gate is making
    allw = [x for v in buckets.values() for x in v]
    ch = buckets.get("choppy", [])
    if ch and allw:
        print("\n=== the gate's actual decision: choppy ONLY vs everything ===")
        for name, b in (("choppy only", ch), ("all labels", allw)):
            vals = [x["total"] for x in b]
            sd = statistics.stdev(vals) if len(vals) > 1 else 0
            print("  %-14s n=%-6d mean %+.4f  sd %.4f  mean/sd %.2f  pos %.0f%%" % (
                name, len(b), statistics.mean(vals), sd,
                statistics.mean(vals) / sd if sd else 0,
                sum(1 for v in vals if v > 0) / len(vals) * 100))

        # required n for a difference between choppy and the rest to be readable
        other = [x["total"] for x in allw if x is not None] and \
                [x["total"] for lab, v in buckets.items() if lab != "choppy" for x in v]
        a, bb = [x["total"] for x in ch], other
        if len(a) > 1 and len(bb) > 1:
            sp = ((statistics.stdev(a) ** 2 / len(a)) + (statistics.stdev(bb) ** 2 / len(bb))) ** 0.5
            diff = statistics.mean(a) - statistics.mean(bb)
            print("\n  choppy vs rest: diff %+.4f  se %.4f  t=%.2f" % (
                diff, sp, diff / sp if sp else 0))
            need = (2 * 1.96 * statistics.stdev(a) / diff) ** 2 if abs(diff) > 1e-9 else float("inf")
            print("  windows needed per arm to detect this diff at 95%%: %.0f"
                  % need if need != float("inf") else "  diff ~0: no sample size helps")
        print("\n  A label covering a minority of windows (trending below) cannot be")
        print("  validated on this sample however attractive its mean looks.")

    # --- the entry statistic the gate would need -----------------------------
    print("\n=== is the label correlated with the statistic that DRIVES harvest? ===")
    for label in ("choppy", "trending", "high_volatility"):
        b = buckets.get(label)
        if not b:
            continue
        pp = [x["path"] for x in b]
        print("  %-17s path%% median %.2f  (harvest driver)" % (label, statistics.median(pp)))
    print("  If these are close, the label does not distinguish 'good grid weather'.")


if __name__ == "__main__":
    main()
