#!/usr/bin/env python3
"""Grid symbol scan: which symbols structurally favour a grid?

Ranking statistics (per NON-overlapping 24h segment):
  path%     = distance travelled — the HARVEST driver
  path/|net| = the profit criterion; the grid profits iff this exceeds N
  escape%   = how often price leaves the band (the band's real job)

Float is a shared market factor (all symbols fall together), so the pooled float is NOT
independent evidence — report it, do not treat it as symbol-specific.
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


def hourly(exchange, sym, limit=1000):
    rows = exchange.candles(sym, "1H", limit)
    return [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4])}
            for r in sorted(rows, key=lambda x: int(x[0]))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--hours", type=int, default=1000)
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    args = ap.parse_args()
    capital, band = args.capital, args.band

    ex = OKX(load_config())
    data = {}
    print("=== structural scan (non-overlapping 24h segments, %d bars) ===\n" % args.hours)
    print("  %-12s %-6s %-10s %-9s %-11s %s" % (
        "symbol", "segs", "path%med", "|net|%med", "path/|net|", "verdict"))
    for sym in [s.strip() for s in args.symbols.split(",") if s.strip()]:
        try:
            rows = hourly(ex, sym, args.hours)
        except Exception as exc:
            print("  %-12s fetch failed: %s" % (sym, str(exc)[:50]))
            continue
        segs = segments(rows, 24)
        if len(segs) < 5:
            print("  %-12s only %d segments" % (sym, len(segs)))
            continue
        st = [path_stats(s) for s in segs]
        ratios = [x["ratio"] for x in st if x["ratio"]]
        med_ratio = statistics.median(ratios) if ratios else float("nan")
        data[sym] = segs
        verdict = "favours N<%.0f" % med_ratio if med_ratio else "?"
        print("  %-12s %-6d %-10.2f %-9.2f %-11.2f %s" % (
            sym, len(segs), statistics.median(x["path"] for x in st),
            statistics.median(x["net"] for x in st), med_ratio, verdict))
    print("\n  profit criterion: grid profits iff path/|net| > N (so N must sit under it)")
    print("  segments of different symbols SHARE calendar windows (one market) —")
    print("  the pooled count is the window count, not the sum of this column.")

    print("\n=== result at the LIVE geometry (%+.0f%%, N=6, %.0fU) ===" % (band * 100, capital))
    print("  %-12s %-8s %-10s %-10s %-10s %s" % (
        "symbol", "cycles", "harvest", "float", "total", "escape%"))
    agg = []
    for sym, segs in data.items():
        outs = [simulate(s, band, 6, capital) for s in segs]
        h = statistics.mean(o["harvest"] for o in outs)
        f = statistics.mean(o["float"] for o in outs)
        cyc = statistics.mean(o["cycles"] for o in outs)
        esc = sum(1 for o in outs if o["escaped"]) / len(outs) * 100
        agg.append((sym, h, f, cyc, esc))
        print("  %-12s %-8.1f %+10.4f %+10.4f %+10.4f %.0f" % (
            sym, cyc, h, f, h + f, esc))
    if agg:
        print("  %-12s %-8.1f %+10.4f %+10.4f %+10.4f %.0f" % (
            "POOLED", statistics.mean(x[3] for x in agg),
            statistics.mean(x[1] for x in agg), statistics.mean(x[2] for x in agg),
            statistics.mean(x[1] + x[2] for x in agg),
            statistics.mean(x[4] for x in agg)))
        ranked = sorted(agg, key=lambda x: -(x[1] + x[2]))
        print("\n  by total: " + " > ".join("%s(%+.2f)" % (r[0].split("-")[0], r[1] + r[2])
                                            for r in ranked))
        print("  by harvest only (direction-free): " +
              " > ".join("%s(%.3f)" % (r[0].split("-")[0], r[1])
                         for r in sorted(agg, key=lambda x: -x[1])))

    print("\n=== N sweep, pooled (%+.0f%%, %.0fU) ===" % (band * 100, capital))
    print("  %-5s %-9s %-10s %-10s %-10s %s" % ("N", "spacing", "harvest", "float", "total", "escape%"))
    for n in (3, 4, 6, 8, 12, 20):
        H, F, E, k = 0.0, 0.0, 0.0, 0
        for sym, segs in data.items():
            outs = [simulate(s, band, n, capital) for s in segs]
            H += statistics.mean(o["harvest"] for o in outs)
            F += statistics.mean(o["float"] for o in outs)
            E += sum(1 for o in outs if o["escaped"]) / len(outs) * 100
            k += 1
        print("  %-5d %-9s %+10.4f %+10.4f %+10.4f %.0f" % (
            n, "%.2f%%" % (2 * band * 100 / n), H / k, F / k, (H + F) / k, E / k))


if __name__ == "__main__":
    main()
