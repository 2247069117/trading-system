#!/usr/bin/env python3
"""The opening-inventory index must not depend on floating-point luck.

`levels_for` centres the band on the start price, so `levels[n // 2]` equals the start
price exactly and `(start - lo) / step` is an exact half-integer. Truncating that ratio
therefore lets floating-point error decide the index, and for roughly half of all start
prices it lands one LOW. The consequence is not cosmetic: `last` starts one level lower,
so the very first up-move sells a grid at `levels[idx + 1]` — the opening price itself —
booking a full spacing of harvest for a round trip that never happened.

Measured against the venue: the 09-16 round (N=6, ±8%, 14.2h) ran arbitrageNum=0 with 3
buys and no grid sell, while the buggy model reported cycles=1 and harvest=+0.1111U.
Across the four real rounds the bug inflated harvest 4.76x. After the fix the model's
cycle count matches the exchange on all four.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from grid_model import levels_for, opening_inventory, simulate  # noqa: E402


class OpeningInventoryIndex(unittest.TestCase):
    def test_index_is_stable_for_start_prices_that_break_truncation(self):
        """These three starts all sit exactly on a level; all must yield the same index."""
        for n, expected in ((6, 3), (20, 10), (10, 5)):
            for start in (76229.8, 76197.1, 75330.5, 76900.0, 74356.7, 80000.0):
                idx, _, _ = opening_inventory(start, 0.08, n, 25.0)
                self.assertEqual(
                    idx, expected,
                    "start=%s n=%d gave idx=%d, expected %d" % (start, n, idx, expected))

    def test_index_matches_the_venue_on_the_measured_round(self):
        """The 09-16 round: runPx 76197.1, 6 grids, and the venue filled THREE buys.

        Only the COUNT is asserted. The venue's per-grid size does not equal `quoteSz / n`
        (measured 4.2739U against 4.1667U, +2.6%, and six such grids exceed the 25U
        deposit), so the model's base is ~2.5% low. That is a known open item recorded in
        `grid_model`'s docstring — asserting a specific base quantity here would freeze the
        wrong number.
        """
        idx, base_qty, per_grid = opening_inventory(76197.1, 0.08, 6, 25.0)
        self.assertEqual(idx, 3, "venue bought 3 grids at open, model must agree")
        venue_base = 0.0001681129
        self.assertLess(abs(base_qty - venue_base) / venue_base, 0.05,
                        "model base is within 5%% of the venue's, gap is a documented item")

    def test_index_never_exceeds_the_level_count(self):
        for start in (1000.0, 50000.0, 200000.0):
            for n in (2, 3, 6, 20):
                idx, _, _ = opening_inventory(start, 0.08, n, 25.0)
                self.assertGreaterEqual(idx, 0)
                self.assertLessEqual(idx, n)

    def test_no_phantom_cycle_when_price_only_touches_the_open(self):
        """A segment that oscillates inside the first spacing must book ZERO cycles.

        This is the bug's signature: with the index one low, a touch of the opening price
        is enough to 'sell' a grid and credit a full spacing.
        """
        start = 76229.8
        step = levels_for(start, 0.08, 6)[2]
        # wander up to the open price and back down, never reaching the next level up
        seg = []
        px = start
        for i in range(40):
            px = start - step * 0.4 + step * 0.4 * (i % 2)
            seg.append({"o": px, "h": px + step * 0.1, "l": px - step * 0.1, "c": px})
        out = simulate(seg, 0.08, 6, 25.0)
        self.assertEqual(out["cycles"], 0,
                         "booked %d cycle(s) without reaching an adjacent level"
                         % out["cycles"])
        self.assertAlmostEqual(out["harvest"], 0.0, places=9)

    def test_a_real_round_trip_still_credits_exactly_one_spacing(self):
        """The fix must not suppress genuine cycles."""
        start = 76229.8
        step = levels_for(start, 0.08, 6)[2]
        up = start + step * 1.5
        seg = [{"o": start, "h": start, "l": start, "c": start},
               {"o": start, "h": up, "l": start, "c": up},
               {"o": up, "h": up, "l": up, "c": up}]
        out = simulate(seg, 0.08, 6, 25.0)
        self.assertEqual(out["cycles"], 1)
        per_grid = 25.0 / 6
        self.assertAlmostEqual(out["harvest"], per_grid * step / (start + step), places=9)


if __name__ == "__main__":
    unittest.main()