#!/usr/bin/env python3
"""Resolution-corrected grid economics: turn the 1h upper bound into an expectation.

The 1h model is an UPPER BOUND and this study exists to measure by how much. Mechanism:
a bar's high/low proves a level was touched, but cannot say whether the price travelled
between that level and the next one within the same bar. A 1h bar therefore credits round
trips that 1h data cannot resolve, while the loss side (holding inventory through a
selloff) is real at any resolution. Fine bars can only take harvest away, never add it.

Method: fetch the same calendar period at several resolutions, cut it into identical
non-overlapping windows, run the SAME simulate() at each, and report the delta. Then apply
the measured bias to the 1h-based harvest to get the expectation the decision should use.

Candles are cached on disk because a 6000-bar 5m fetch takes ~80s and this gets re-run.
"""
from __future__ import annotations

import argparse
import datetime
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX
from grid_model import simulate

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "runtime" / "candle_cache"
MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1H": 60}


def load_candles(ex, inst, bar, count, max_age_h=6):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / ("%s_%s_%d.json" % (inst.replace("-", ""), bar, count))
    if path.exists() and (time.time() - path.stat().st_mtime) / 3600 < max_age_h:
        raw = json.loads(path.read_text())
        print("    cache hit  %-4s %5d bars  (%s)" % (bar, len(raw), path.name))
        return raw
    rows = ex.candles(inst, bar, count)
    out = [{"t": int(r[0]) // 1000, "o": float(r[1]), "h": float(r[2]),
            "l": float(r[3]), "c": float(r[4])}
           for r in sorted(rows, key=lambda x: int(x[0]))]
    path.write_text(json.dumps(out))
    print("    fetched    %-4s %5d bars  (%s)" % (bar, len(out), path.name))
    return out


def windows(rows, bar, hours):
    width = max(2, hours * 60 // MINUTES[bar])
    return [rows[i:i + width] for i in range(0, len(rows) - width, width)]


def clip(rows, t0, t1):
    return [r for r in rows if t0 <= r["t"] <= t1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC-USDT")
    ap.add_argument("--capital", type=float, default=25.0)
    ap.add_argument("--band", type=float, default=0.08)
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--bars", default="1H:2000,15m:3000,5m:6000",
                    help="bar:count pairs, coarse first")
    ap.add_argument("--funding", type=float, default=0.00465,
                    help="per-settlement funding %% (short earns this when positive)")
    args = ap.parse_args()
    cap, band, N = args.capital, args.band, args.n

    ex = OKX(load_config())
    specs = [s.split(":") for s in args.bars.split(",")]
    print("fetching %s" % args.symbol)
    data = {}
    for bar, count in specs:
        count = int(count)
        try:
            data[bar] = load_candles(ex, args.symbol, bar, count)
        except Exception as exc:
            print("    %-4s failed: %s" % (bar, str(exc)[:60]))
    if len(data) < 2:
        print("need at least two resolutions"); return

    t0 = max(r[0]["t"] for r in data.values())
    t1 = min(r[-1]["t"] for r in data.values())
    span_h = (t1 - t0) / 3600
    print("\ncommon period: %.1f hours (%.1f days)  %s .. %s" % (
        span_h, span_h / 24,
        datetime.datetime.fromtimestamp(t0, datetime.timezone.utc).strftime("%F %H:%M"),
        datetime.datetime.fromtimestamp(t1, datetime.timezone.utc).strftime("%F %H:%M")))

    order = sorted(data, key=lambda b: -MINUTES[b])
    print("\n=== resolution effect, identical windows ===")
    for hours in (6, 12, 24):
        if span_h < hours * 3:
            continue
        print("\n  window = %dh   band=+-%.0f%%  N=%d  %.0fU" % (hours, band * 100, N, cap))
        print("    %-5s %-8s %-11s %-11s %-11s %-9s %s" % (
            "bar", "windows", "harvest", "float", "total", "cycles", "esc%"))
        res = {}
        for bar in order:
            wins = windows(clip(data[bar], t0, t1), bar, hours)
            if len(wins) < 2:
                continue
            outs = [simulate(w, band, N, cap) for w in wins]
            agg = {k: statistics.mean(o[k] for o in outs)
                   for k in ("harvest", "float", "total", "cycles")}
            res[bar] = agg
            print("    %-5s %-8d %+11.4f %+11.4f %+11.4f %-9.2f %.0f" % (
                bar, len(wins), agg["harvest"], agg["float"], agg["total"],
                agg["cycles"], 100 * sum(1 for o in outs if o["escaped"]) / len(outs)))
        if len(res) >= 2:
            fine = min(res, key=lambda b: MINUTES[b])
            coarse = max(res, key=lambda b: MINUTES[b])
            if res[coarse]["harvest"] != 0:
                ratio = res[fine]["harvest"] / res[coarse]["harvest"]
                print("    -> harvest bias %s/%s = %.2fx  (coarse %s)"
                      % (fine, coarse, ratio,
                         "OVERSTATES" if ratio < 1 else "understates"))

    # --- apply the measured bias to the decision number ----------------------
    print("\n=== decision number: resolution-corrected expectation ===")
    for hours in (24,):
        fine = min(data, key=lambda b: MINUTES[b])
        coarse = max(data, key=lambda b: MINUTES[b])
        wf = windows(clip(data[fine], t0, t1), fine, hours)
        wc = windows(clip(data[coarse], t0, t1), coarse, hours)
        if len(wf) < 2 or len(wc) < 2:
            continue
        of = [simulate(w, band, N, cap) for w in wf]
        oc = [simulate(w, band, N, cap) for w in wc]
        hf = statistics.mean(o["harvest"] for o in of)
        hc = statistics.mean(o["harvest"] for o in oc)
        per_day = 24.0 / hours
        # hedged: the float term is neutralised, so harvest (at the FINEST resolution)
        # plus funding EARNED by the short hedge leg is the whole P&L.
        fund_day = cap * 0.5 * (args.funding / 100) * 3
        print("  harvest @%s (finest)  %+.4f U/%dh  ->  %+.4f U/day"
              % (fine, hf, hours, hf * per_day))
        print("  harvest @%s (coarse)  %+.4f U/%dh  ->  %+.4f U/day"
              % (coarse, hc, hours, hc * per_day))
        print("  resolution bias            %.2fx" % (hf / hc if hc else 0))
        print("  funding earned by hedge    %+.4f U/day (at %.5f%%/settlement)"
              % (fund_day, args.funding))
        net = hf * per_day + fund_day
        print("  --------------------------------------------------")
        print("  HEDGED expectation         %+.4f U/day  (%.4f%% of capital/day)"
              % (net, 100 * net / cap))
        print("    on a 130U account: %+.3f U/day, %+.1f U/month" % (net * 130 / cap, net * 130 / cap * 30))
        print("    annualised  %+.1f%% if the rate holds" % (100 * net / cap * 365))
        print("  SPOT (unhedged, live)      %+.4f U/day"
              % (statistics.mean(o["total"] for o in of) * per_day))
        print("\n  CAVEAT: %d windows at %s, %d at %s — SEQUENTIAL, one market."
              % (len(wf), fine, len(wc), coarse))
        print("  Still an estimate: the fine series is %.1f days and covers one regime." % (span_h / 24))


if __name__ == "__main__":
    main()