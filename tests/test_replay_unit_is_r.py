"""Replay outcomes must be in R, or the promotion gate is reading the wrong quantity.

`strategy_registry.score()` aggregates replay records ACROSS symbols into one profit
factor, one net PnL and one drawdown ratio. `replay._simulation_result` used to return a
PRICE MOVE - a fraction of a position times a price change - with the position being one
unit of the symbol. One unit of ETH (2600 U) and one unit of XRP (1.36 U) therefore
differed by ~1900x in notional, and the aggregate mostly measured which symbol was
expensive. Measured on baseline-13's 634 records: ETH supplied 94.9% of gross profit and
XRP 0.1% from the same nominal size.

These tests pin the fix and, more importantly, the PROPERTY that was missing: two trades
that risk the same fraction of equity must contribute comparably, whatever the symbol's
price. A test that only checked "the number is divided by risk" would pass on a
reintroduced price-move bug that happened to divide by something else.
"""
import json
import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from replay import _new_simulation, _simulate  # noqa: E402

BASE = {"taker_fee_pct": 0.0, "expected_slippage_pct": 0.0, "expected_funding_pct": 0.0,
        "reduce_at_hours": 24, "close_at_hours": 48, "emergency_move_pct": 0.99,
        "profit_ratchet": False}


def candidate(entry, stop, direction="long", tp1=None, tp2=None, at="2026-09-05T00:00:00+00:00"):
    risk = abs(entry - stop)
    sign = 1 if direction == "long" else -1
    return {"direction": direction, "entry": entry, "stop": stop,
            "tp1": tp1 if tp1 is not None else entry + sign * risk * 3,
            "tp2": tp2 if tp2 is not None else entry + sign * risk * 3.5,
            "created_at": at, "symbol": "X-USDT-SWAP"}


def bar(hour, price, high=None, low=None):
    return {"created_at": "2026-09-05T%02d:00:00+00:00" % hour, "price": price,
            "candles_1h": [[str(1788566400000 + hour * 3600000), str(price),
                            str(high if high is not None else price),
                            str(low if low is not None else price), str(price),
                            "1", "0", "0", "1"]]}


class UnitIsRTests(unittest.TestCase):
    def test_a_full_stop_is_minus_one_r(self):
        """The defining property: losing at the stop costs exactly what was risked."""
        cand = candidate(entry=100.0, stop=90.0)
        result = _simulate(cand, [bar(1, 89.0, high=95.0, low=89.0)], BASE)
        self.assertEqual(result["exit_reason"], "stop_loss")
        self.assertAlmostEqual(result["net_pnl"], -1.0, places=9)
        self.assertEqual(result["unit"], "R")

    def test_a_stop_at_ten_percent_is_still_minus_one_r(self):
        """Same loss of RISK, different price distance - the unit must not see the price."""
        cand = candidate(entry=100.0, stop=90.0)
        wide = candidate(entry=100.0, stop=99.0)
        for name, item in (("10% stop", cand), ("1% stop", wide)):
            result = _simulate(item, [bar(1, item["stop"] - 1, high=item["entry"], low=item["stop"] - 1)], BASE)
            self.assertAlmostEqual(result["net_pnl"], -1.0, places=9, msg=name)

    def test_the_aggregate_is_symbol_price_independent(self):
        """The defect: a 2600 U symbol and a 1.36 U symbol must contribute comparably.

        Before the fix the same R outcome produced ~1900x different `net_pnl`, which is why
        ETH dominated the gate's profit factor.
        """
        cheap = candidate(entry=1.36, stop=1.224)       # XRP-like
        dear = candidate(entry=2600.0, stop=2340.0)     # ETH-like
        results = []
        for item in (cheap, dear):
            result = _simulate(item, [bar(1, item["stop"] - item["entry"] * 0.01,
                                          high=item["entry"], low=item["stop"] - 1)], BASE)
            results.append(result["net_pnl"])
        self.assertAlmostEqual(results[0], -1.0, places=9)
        self.assertAlmostEqual(results[1], -1.0, places=9)
        self.assertLess(abs(results[0] - results[1]), 1e-9,
                        "two identical risk outcomes must not differ by the symbol's price")

    def test_costs_are_expressed_in_r_and_match_max_friction_r(self):
        """Cost as a fraction of R is what `max_friction_r` bounds, so it must be readable."""
        config = {**BASE, "taker_fee_pct": 0.0005, "expected_slippage_pct": 0.0005,
                  "expected_funding_pct": 0.0003}
        cand = candidate(entry=100.0, stop=98.2)        # a 1.8% friction-floor stop
        result = _simulate(cand, [bar(1, 100.0)], config)   # horizon exit, no price move
        # (2*0.0005 + 0.0005 + 0.0003) * notional / (0.018 * notional) = 0.10
        self.assertAlmostEqual(result["costs"], 0.1, places=6)

    def test_net_is_still_gross_minus_costs(self):
        """The division must not break the identity it normalises."""
        config = {**BASE, "taker_fee_pct": 0.0005, "expected_slippage_pct": 0.0005,
                  "expected_funding_pct": 0.0003}
        cand = candidate(entry=100.0, stop=95.0)
        result = _simulate(cand, [bar(1, 105.0, high=105.0, low=100.0)], config)
        self.assertAlmostEqual(result["net_pnl"],
                               result["gross_pnl"] - result["costs"], places=9)

    def test_a_partial_tp1_exit_reports_the_fraction_taken(self):
        """Half out at tp1 must be worth half the tp1 distance, not half a coin."""
        cand = candidate(entry=100.0, stop=90.0, tp1=110.0, tp2=135.0)
        result = _simulate(cand, [bar(1, 111.0, high=111.0, low=100.0)], BASE)
        legs = result["exit_legs"]
        self.assertEqual(legs[0]["reason"], "tp1")
        # The quantity is a FRACTION of the position, so "half" is 0.5 whatever the symbol.
        self.assertAlmostEqual(legs[0]["quantity"], 0.5, places=9)
        # ... and that leg is worth half the tp1 distance measured in R: 10 price / 10 risk.
        contribution = (legs[0]["price"] - cand["entry"]) * legs[0]["quantity"] / 10.0
        self.assertAlmostEqual(contribution, 0.5, places=9)

    def test_a_candidate_without_a_risk_distance_is_rejected(self):
        """No R distance means no unit; silently returning a price move is the old bug."""
        cand = candidate(entry=100.0, stop=100.0)
        with self.assertRaisesRegex(ValueError, "no risk distance"):
            _simulate(cand, [bar(1, 101.0)], BASE)


class StatsRejectsForeignUnitsTests(unittest.TestCase):
    def test_mixing_units_is_refused_rather_than_summed(self):
        """A currency-denominated record must not be added to an R-denominated one."""
        from strategy_registry import _stats
        with self.assertRaisesRegex(ValueError, "not in R"):
            _stats([{"net_pnl": 1.0, "unit": "R"}, {"net_pnl": 0.5, "unit": "USDT"}])

    def test_records_without_a_unit_field_are_still_accepted(self):
        """Live trade results carry no unit and are aggregated by a different path; the
        replay path must keep accepting older-shaped records it has already validated."""
        from strategy_registry import _stats
        stats = _stats([{"net_pnl": 2.0}, {"net_pnl": -1.0}])
        self.assertEqual(stats["trades"], 2)
        self.assertAlmostEqual(stats["profit_factor"], 2.0)


if __name__ == "__main__":
    unittest.main()
