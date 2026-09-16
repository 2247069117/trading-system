#!/usr/bin/env python3
"""Is the symbol ranking STABLE, or is it 41 days of noise?

The scan ranked 12 symbols by `path/|net|`. A ranking that a model could act on must
survive an out-of-sample split; if the halves disagree, the ranking is a property of the
window, not of the symbol, and neither an LLM nor a human should select on it.

Method: split each symbol's segments into first half / second half (same calendar
windows for every symbol, so the halves are market regimes, not symbol properties), rank
by median path/|net| within each half, and report rank correlation + how many symbols
stay in the top quartile across both halves.

Also reports the dispersion of the per-symbol mean result, because a mean with a wide
spread across segments is not a symbol property either.
"""
from __future__ import annotations

import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import path_stats, segments, simulate

SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "DOGE-USDT", "ADA-USDT",
           "AVAX-USDT", "LINK-USDT", "DOT-USDT", "LTC-USDT", "BCH-USDT", "TRX-USDT")
CAPITAL, BAND, N = 25.0, 0.08, 6


def hourly(ex, sym, limit=1000):
    rows = ex.candles(sym, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def spearman(a, b):
    """Rank correlation without scipy: Pearson on ranks."""
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        for pos, i in enumerate(order):
            r[i] = pos
        return r
    ra, rb = ranks(a), ranks(b)
    ma, mb = statistics.mean(ra), statistics.mean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    da = sum((x - ma) ** 2 for x in ra) ** 0.5
    db = sum((y - mb) ** 2 for y in rb) ** 0.5
    return num / (da * db) if da and db else 0.0


def main():
    ex = OKX(load_config())
    raw = {}
    for sym in SYMBOLS:
        try:
            raw[sym] = segments(hourly(ex, sym, 1000), 24)
        except Exception as exc:
            print("skip %s: %s" % (sym, str(exc)[:40]))
    print("loaded %d symbols, %d segments each\n" % (len(raw), len(next(iter(raw.values())))))

    # --- split-half rank stability -------------------------------------------
    first, second = {}, {}
    for sym, segs in raw.items():
        half = len(segs) // 2
        for label, part, store in (("A", segs[:half], first), ("B", segs[half:], second)):
            rr = [path_stats(s)["ratio"] for s in part]
            rr = [x for x in rr if x]
            store[sym] = statistics.median(rr) if rr else 0.0
    syms = sorted(first)
    va, vb = [first[s] for s in syms], [second[s] for s in syms]
    rho = spearman(va, vb)
    print("=== split-half stability of the path/|net| ranking ===")
    print("  %-12s %-12s %-12s" % ("symbol", "half A", "half B"))
    for s in syms:
        print("  %-12s %-12.2f %-12.2f" % (s, first[s], second[s]))
    print("\n  Spearman rank correlation between halves: %.3f" % rho)
    top_a = {s for s, v in sorted(first.items(), key=lambda kv: -kv[1])[:3]}
    top_b = {s for s, v in sorted(second.items(), key=lambda kv: -kv[1])[:3]}
    print("  top-3 in A: %s" % ", ".join(sorted(top_a)))
    print("  top-3 in B: %s" % ", ".join(sorted(top_b)))
    print("  agreement: %d of 3" % len(top_a & top_b))

    # --- per-symbol dispersion of the RESULT, not just the ranking ------------
    print("\n=== per-symbol result dispersion (>=8%%/N=6/25U, %d segs) ===" % len(
        next(iter(raw.values()))))
    print("  %-12s %-10s %-10s %-10s %-9s %s" % (
        "symbol", "mean", "median", "stdev", "pos%", "mean/stdev"))
    rows = []
    for sym, segs in raw.items():
        vals = [simulate(s, BAND, N, CAPITAL)["total"] for s in segs]
        m = statistics.mean(vals)
        sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
        pos = sum(1 for v in vals if v > 0) / len(vals) * 100
        rows.append((sym, m, statistics.median(vals), sd, pos))
        print("  %-12s %+10.4f %+10.4f %-10.4f %-9.0f %s" % (
            sym, m, statistics.median(vals), sd, pos,
            "%.2f" % (m / sd) if sd else "n/a"))
    print("\n  A mean far smaller than the stdev means the sign of any single window is")
    print("  noise — a 'best symbol' claim from such data is a claim about the window.")
    pooled = [simulate(s, BAND, N, CAPITAL)["total"]
              for segs in raw.values() for s in segs]
    print("  pooled mean %+.4f  stdev %.4f  n=%d segments (shared windows, not independent)"
          % (statistics.mean(pooled), statistics.stdev(pooled), len(pooled)))


if __name__ == "__main__":
    main()
