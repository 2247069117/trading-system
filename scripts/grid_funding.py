#!/usr/bin/env python3
"""Funding-rate cost of a SHORT hedge leg, from the exchange's own history.

Sign convention that must not be got wrong (an earlier version of this study had it
backwards):

    funding > 0  ->  LONGS pay, SHORTS receive
    funding < 0  ->  LONGS receive, SHORTS pay

A hedge leg against a spot grid's long inventory is a SHORT, so its funding P&L is
`+ funding_rate` per settlement on the hedge notional. The published `fundingRate` for the
upcoming window is a forecast; `realizedRate` is what actually settled — use the realised
series and say so.

Outputs the distribution (mean/median/percentiles), the fraction of settlements that cost
the short money, and the resulting daily cost per unit of hedged notional at each
percentile. The question being answered is NOT "what does funding cost today" but "what is
the worst plausible sustained funding, and does the harvest still survive it".
"""
from __future__ import annotations

import argparse
import datetime
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import load_config
from okx import OKX


def history(ex, inst, pages=8, limit=100):
    """Walk the funding history backwards; returns oldest-first."""
    out, cursor = [], None
    for _ in range(pages):
        params = {"instId": inst, "limit": str(limit)}
        if cursor:
            params["after"] = cursor
        try:
            batch = ex.request("GET", "/api/v5/public/funding-rate-history", params)
        except Exception as exc:
            print("  fetch stopped: %s" % str(exc)[:70])
            break
        if not batch:
            break
        out.extend(batch)
        cursor = batch[-1].get("fundingTime")
        if len(batch) < limit:
            break
    seen, rows = set(), []
    for r in out:
        t = r.get("fundingTime")
        if t in seen:
            continue
        seen.add(t)
        rate = r.get("realizedRate") or r.get("fundingRate")
        try:
            rows.append({"t": int(t) // 1000, "rate": float(rate)})
        except (TypeError, ValueError):
            continue
    rows.sort(key=lambda x: x["t"])
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inst", default="BTC-USDT-SWAP")
    ap.add_argument("--pages", type=int, default=8)
    ap.add_argument("--notional", type=float, default=9.65,
                    help="hedge notional, e.g. a grid's base exposure in U")
    args = ap.parse_args()

    ex = OKX(load_config())
    rows = history(ex, args.inst, args.pages)
    if not rows:
        print("no funding history"); return
    span_days = (rows[-1]["t"] - rows[0]["t"]) / 86400
    rates = [r["rate"] for r in rows]
    print("=== %s funding history (realizedRate) ===" % args.inst)
    print("  %d settlements over %.1f days (%.1f/day)"
          % (len(rows), span_days, len(rows) / max(span_days, 1e-9)))
    print("  %s .. %s" % (
        datetime.datetime.fromtimestamp(rows[0]["t"], datetime.timezone.utc).strftime("%F"),
        datetime.datetime.fromtimestamp(rows[-1]["t"], datetime.timezone.utc).strftime("%F")))

    rates_sorted = sorted(rates)
    q = lambda p: rates_sorted[min(len(rates_sorted) - 1, int(len(rates_sorted) * p))]

    # SHORT receives positive funding: cost to the short = -rate (negative cost = income)
    short_pnl_per_settlement = [r for r in rates]
    print("\n  per-settlement rate (%):")
    print("    mean %+.5f   median %+.5f   min %+.5f   max %+.5f"
          % (statistics.mean(rates) * 100, statistics.median(rates) * 100,
             min(rates) * 100, max(rates) * 100))
    print("    p05 %+.5f  p25 %+.5f  p75 %+.5f  p95 %+.5f"
          % (q(.05) * 100, q(.25) * 100, q(.75) * 100, q(.95) * 100))
    neg = sum(1 for r in rates if r < 0)
    print("\n  settlements where funding is NEGATIVE (the short PAYS): %d / %d = %.0f%%"
          % (neg, len(rates), 100 * neg / len(rates)))
    print("  (positive funding = longs pay shorts, so a short hedge EARNS)")

    per_day_settlements = len(rows) / max(span_days, 1e-9)
    print("\n=== cost to a SHORT hedge of %.2fU, U/day ===" % args.notional)
    def daily(rate):
        return args.notional * rate * per_day_settlements
    print("  at MEAN    rate %+.5f%%  ->  %+.5f U/day" % (statistics.mean(rates) * 100, daily(statistics.mean(rates))))
    print("  at MEDIAN  rate %+.5f%%  ->  %+.5f U/day" % (statistics.median(rates) * 100, daily(statistics.median(rates))))
    print("  at p05     rate %+.5f%%  ->  %+.5f U/day (good tail for the short)" % (q(.05) * 100, daily(q(.05))))
    print("  at p95     rate %+.5f%%  ->  %+.5f U/day (bad tail)" % (q(.95) * 100, daily(q(.95))))
    print("  positive cost means the short PAYS; negative means it is PAID")

    # --- worst sustained stretch, not just the worst single print ------------
    print("\n=== worst sustained funding for the short (rolling windows) ===")
    for win in (3, 9, 21):          # 1 day, 3 days, 7 days at 3/day
        if len(rows) < win:
            continue
        worst = max(
            sum(rows[i + j]["rate"] for j in range(win)) / win
            for i in range(len(rows) - win))
        print("  worst %d-settlement mean %+.5f%%  -> a short pays %+.5f U/day on %.2fU"
              % (win, worst * 100, -args.notional * worst * per_day_settlements, args.notional))

    # --- does the harvest survive it? ----------------------------------------
    print("\n=== survival check against the measured harvest ===")
    harvest_per_day = 0.1175            # measured, 24h windows, +-8%/N=6/25U
    hc_mean = -daily(statistics.mean(rates))
    hc_p95 = -daily(q(.95))
    print("  harvest            %+.4f U/day" % harvest_per_day)
    print("  hedge funding at mean %+.4f U/day" % hc_mean)
    print("  hedge funding at p95  %+.4f U/day" % hc_p95)
    print("  net at mean        %+.4f U/day   (%.0f%% of harvest survives)"
          % (harvest_per_day - hc_mean,
             100 * (harvest_per_day - hc_mean) / harvest_per_day))
    print("  net at p95         %+.4f U/day   (%.0f%% of harvest survives)"
          % (harvest_per_day - hc_p95,
             100 * (harvest_per_day - hc_p95) / harvest_per_day))
    print("\n  CAVEAT: %d settlements is ~%.0f days — one regime. Funding in sustained"
          % (len(rows), span_days))
    print("  bull markets can exceed the p95 seen here, so treat p95 as a floor on the tail.")


if __name__ == "__main__":
    main()
