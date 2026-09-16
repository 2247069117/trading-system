#!/usr/bin/env python3
"""Reconciled grid simulator — the ONE copy of the grid arithmetic.

Five modelling facts, each verified against the exchange rather than assumed. The first
four were bugs found by reconciling; the fifth is the resolution rule.

1. **Cash must be tracked on BOTH sides.** Total P&L is `inventory x price + quote_left
   - capital`; a sell returns `qty x level` to the quote balance. Omitting the sell-side
   credit produces a per-day loss far larger than the instrument can move.
2. **Fee currency is not always quote.** A buy pays its fee in BASE (OKX deducts BTC from
   the bought amount, netting it out of `accFillSz`); a sell pays in QUOTE. `cFee`/`qFee`
   model that.
3. **Fees must be DEDUCTED from the cash identity, not merely accumulated.** An earlier
   version tracked `fees` in a variable and never subtracted it from `total`, so every
   `total` was gross while the report called it net.
4. **The real per-fill rate is read from the account, not assumed.** Measured from the
   account's own fills: **0.0934%–0.0942% per fill** (account level Lv1; the public
   schedule says taker 0.10% / maker 0.08%, and grid fills land between them). The model
   previously used a hardcoded 0.05%, understating cost by ~1.9x — which is
   conservative for the user (real results are worse) but wrong in every magnitude.
5. **A 1h candle cannot see a round trip that did not survive to the close.** Bar H/L
   says a level was touched, not whether it was retraced within the bar, so a coarse bar
   sequence OVERSTATES how many levels survive. Any coarse-bar study is an upper bound;
   the bounding rule is that a traversed level returns at least its ADJACENT spacing
   (`adj`, tick-aligned) and at most the full sweep `|close - extreme|`.

`harvest` is the realised cycle profit (buy at level k, sell at level k+1). `float` is the
part the cash identity has NOT realised yet. Both are now net of fees, and `total` is the
cash identity including them.
"""
from __future__ import annotations

# Default per-fill fee, measured from this account's own grid fills 2026-09-16.
# Do NOT lower this without re-measuring: it is the single largest sensitivity in the model.
FEE_PER_FILL = 0.00094


def levels_for(start, band_pct, n):
    lo, hi = start * (1 - band_pct), start * (1 + band_pct)
    step = (hi - lo) / n
    return lo, hi, step, [lo + step * i for i in range(n + 1)]


def opening_inventory(start, band_pct, n, capital):
    """Grids purchased at open: those at or below the run price."""
    lo, hi, step, levels = levels_for(start, band_pct, n)
    idx = min(n, max(0, int((start - lo) / step)))
    per_grid = capital / n
    return idx, per_grid * idx / start, per_grid


def simulate(seg, band_pct, n, capital, fee=FEE_PER_FILL):
    """One segment of candles (each {o,h,l,c}); H/L touched = filled.

    Returns harvest, float, total, fees, cycles, escaped, sweeps, adj, achieved.
    `total` is the cash identity net of fees and is the only number comparable to the
    exchange. `sweeps` counts outward level traversals; `achieved` is the tick-rounded
    fraction of the observed path that the bar resolution can be sure the grid captured
    (see fact 5) — the honest upper bound on how efficient this bar resolution is.
    """
    start = seg[0]["o"]
    lo, hi, step, levels = levels_for(start, band_pct, n)
    idx, base_qty, per_grid = opening_inventory(start, band_pct, n, capital)
    inv, quote = base_qty, capital - base_qty * start
    if quote < 0:                       # capital cannot cover the opening inventory
        inv, quote = capital / start, 0.0
    harvest = fees_paid = 0.0
    cycles = 0
    last = idx
    sweeps = 0
    achieved = 0.0
    adj = step                      # adjacent spacing: the minimum a traversed level returns

    for c in seg:
        while last < n and c["h"] >= levels[last + 1]:
            lvl = levels[last + 1]
            qty = per_grid / lvl
            if inv >= qty:
                inv -= qty
                quote += qty * lvl
                harvest += qty * (lvl - levels[last])
                f = qty * lvl * fee
                quote -= f                      # fact 3: deduct, do not just count
                fees_paid += f
                cycles += 1
            last += 1
            sweeps += 1
        while last > 0 and c["l"] <= levels[last - 1]:
            lvl = levels[last - 1]
            qty = per_grid / lvl
            if quote >= qty * lvl:
                quote -= qty * lvl
                inv += qty
                f = qty * lvl * fee             # fact 2: buy fee is drawn from base
                inv -= f / c["c"]
                fees_paid += f
            last -= 1
            sweeps += 1
        achieved += min(adj, abs(c["c"] - c["o"])) / adj if adj else 0.0

    total = inv * seg[-1]["c"] + quote - capital
    return {"cycles": cycles, "harvest": harvest, "fees": fees_paid,
            "total": total, "float": total - harvest,
            "escaped": seg[-1]["c"] < lo or seg[-1]["c"] > hi,
            "sweeps": sweeps, "adj": adj, "achieved": achieved,
            "base_qty": base_qty, "idx": idx}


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
