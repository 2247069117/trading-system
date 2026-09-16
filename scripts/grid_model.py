#!/usr/bin/env python3
"""Reconciled grid simulator — the ONE copy of the grid arithmetic.

Two modelling facts, each verified against the exchange rather than assumed:

1. **Cash must be tracked on BOTH sides.** Total P&L is `inventory x price + quote_left
   - capital`; a sell returns `qty x level` to the quote balance. Omitting the sell-side
   credit (or computing float as `inventory x price - base_cost` instead of the cash
   identity) produces a per-day loss far larger than the instrument can move, which is
   how the first version of this model was caught.
2. **Opening inventory is the levels below the run price, not half the capital.** OKX
   buys the levels under `runPx` so there is something to sell. Verified live: N=6 with
   `runPx` just above level 3 left `curBaseSz` at exactly 3 grids, and
   `curBaseSz x (price - avg_cost)` reproduced the reported `floatProfit` to 4 decimals.

`harvest` is the realised cycle profit (buy at level k, sell at level k+1). `float` is
whatever the cash identity has NOT realised yet, so `total == harvest + float` by
construction, matching OKX's `totalPnl == gridProfit + floatProfit`.
"""
from __future__ import annotations


def levels_for(start, band_pct, n):
    lo, hi = start * (1 - band_pct), start * (1 + band_pct)
    step = (hi - lo) / n
    return lo, hi, step, [lo + step * i for i in range(n + 1)]


def opening_inventory(start, band_pct, n, capital):
    """Grids purchased at open: those strictly below the run price."""
    lo, hi, step, levels = levels_for(start, band_pct, n)
    idx = min(n, max(0, int((start - lo) / step)))
    per_grid = capital / n
    return idx, per_grid * idx / start, per_grid


def simulate(seg, band_pct, n, capital, fee=0.0005):
    """One segment of candles (each {o,h,l,c}); H/L touched = filled.

    Returns harvest, float, total, fees, cycles, escaped. `total` is the cash identity
    and is the only number that should ever be compared against the exchange.
    """
    start = seg[0]["o"]
    lo, hi, step, levels = levels_for(start, band_pct, n)
    idx, base_qty, per_grid = opening_inventory(start, band_pct, n, capital)
    inv, quote = base_qty, capital - base_qty * start
    harvest = fees = 0.0
    cycles = 0
    last = idx

    for c in seg:
        while last < n and c["h"] >= levels[last + 1]:
            lvl = levels[last + 1]
            qty = per_grid / lvl
            if inv >= qty:
                inv -= qty
                quote += qty * lvl          # the sell-side credit
                harvest += qty * (lvl - levels[last])
                fees += qty * lvl * fee
                cycles += 1
            last += 1
        while last > 0 and c["l"] <= levels[last - 1]:
            lvl = levels[last - 1]
            qty = per_grid / lvl
            if quote >= qty * lvl:
                quote -= qty * lvl
                inv += qty
                fees += qty * lvl * fee
            last -= 1

    total = inv * seg[-1]["c"] + quote - capital
    return {"cycles": cycles, "harvest": harvest, "fees": fees,
            "total": total, "float": total - harvest,
            "escaped": seg[-1]["c"] < lo or seg[-1]["c"] > hi}


def path_stats(seg):
    """Travelled distance and net displacement, both in % of the opening price."""
    start = seg[0]["o"]
    prev, path = start, 0.0
    for c in seg:
        path += abs(c["c"] - prev)
        prev = c["c"]
    net = abs(seg[-1]["c"] - start) / start * 100
    return {"path": path / start * 100, "net": net,
            "ratio": (path / start * 100) / net if net > 1e-9 else None}


def segments(rows, width=24):
    """NON-overlapping segments — overlapping windows are the standard way to fake power."""
    return [rows[i:i + width] for i in range(0, len(rows) - width, width)]
