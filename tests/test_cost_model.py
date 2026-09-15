"""The cost model decides real verdicts, so it gets its own tests.

Why this file exists: `estimated_cost_fraction` feeds `calculate_rr`, which subtracts
cost from the reward AND adds it to the risk. The figure it returns therefore moves the
entry boundary, and an inflated one silently vetoes live proposals as `rr_too_low`.
Measured against settled records the old figure - which billed the IOC limit band
(`slippage_pct`, a guard) as if it were expected cost - charged 0.32% where the real
round trip was 0.107%, and rejected a trade whose true R:R was comfortably above the
floor. These tests pin the separation and the boundary it controls.
"""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import validate_config
from risk_gate import estimated_cost_fraction, estimated_trade_cost, evaluate
from schema import calculate_rr
from support import base_config, clear_env, restore_env

CALIBRATED = {"taker_fee_pct": 0.0005, "expected_slippage_pct": 0.0005,
              "expected_funding_pct": 0.0003}
STRONG = {"direction": "long", "entry_price": 100.0, "stop_loss": 99.0,
          "tp1": 102.5, "tp2": 104.0, "signal_strength": "strong"}


class CostFractionTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"
        self.config = base_config(**CALIBRATED)

    def test_fraction_is_the_calibrated_sum(self):
        self.assertAlmostEqual(estimated_cost_fraction(self.config),
                               2 * 0.0005 + 0.0005 + 0.0003)

    def test_the_ioc_guard_band_is_not_billed_as_expected_cost(self):
        # `slippage_pct` is the worst price we permit, not the price we expect. If the
        # cost model starts charging it the entry boundary moves for no measured reason.
        loose = dict(self.config, slippage_pct=0.01)
        self.assertAlmostEqual(estimated_cost_fraction(loose),
                               estimated_cost_fraction(self.config))

    def test_the_guard_band_still_bounds_the_entry_limit(self):
        # ...but it must remain available to size_order as the limit band.
        self.assertIn("slippage_pct", self.config)
        self.assertGreaterEqual(self.config["slippage_pct"],
                                self.config["expected_slippage_pct"])

    def test_trade_cost_shares_the_fraction(self):
        # A simulation must not be priced against a different cost model than the one
        # that decides live entries.
        notional = 1000.0
        fraction = estimated_cost_fraction(self.config)
        self.assertAlmostEqual(estimated_trade_cost(notional, notional, self.config),
                               notional * 2 * self.config["taker_fee_pct"]
                               + notional * (fraction - 2 * self.config["taker_fee_pct"]))


class EntryBoundaryTests(unittest.TestCase):
    """The demonstrated regression: the old fraction vetoed a viable trade."""

    def test_the_calibrated_fraction_clears_the_strong_floor(self):
        rr = calculate_rr(STRONG, None, 0.0011)          # measured fees + funding
        self.assertGreaterEqual(rr, 2.0)

    def test_the_retired_fraction_would_have_vetoed_it(self):
        # Kept as a failure-of-record: 0.32% was the gate's old charge and it rejected
        # this proposal outright, which is why throughput was lower than the signal
        # justified. If this ever passes, the cost model has drifted back up.
        self.assertLess(calculate_rr(STRONG, None, 0.0032), 2.0)

    def test_cost_counts_twice_not_once(self):
        # cost is subtracted from reward and added to risk, so the drag is ~2x the
        # fraction. Guards against anyone "simplifying" calculate_rr to one term.
        reward_only = (2.5 - 0.32) / 1.0
        self.assertLess(calculate_rr(STRONG, None, 0.0032), reward_only)


class CostConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"

    def test_the_calibrated_keys_are_required(self):
        # Missing keys are refused explicitly rather than surfacing later as a raw
        # KeyError inside a gate, where the cause would be much harder to read.
        for key in ("expected_slippage_pct", "expected_funding_pct"):
            config = base_config(**CALIBRATED)
            del config[key]
            with self.assertRaises(ValueError) as caught:
                validate_config(config)
            self.assertIn(key, str(caught.exception))

    def test_expected_slippage_cannot_exceed_the_permitted_band(self):
        # Expecting a worse fill than we permit ourselves is incoherent.
        with self.assertRaises(ValueError):
            validate_config(base_config(taker_fee_pct=0.0005, expected_slippage_pct=0.005,
                                        expected_funding_pct=0.0003, slippage_pct=0.002))

    def test_negative_and_oversized_estimates_are_refused(self):
        for value in (-0.0001, 0.5):
            with self.assertRaises(ValueError):
                validate_config(base_config(expected_slippage_pct=value,
                                            expected_funding_pct=0.0003))
            with self.assertRaises(ValueError):
                validate_config(base_config(expected_slippage_pct=0.0005,
                                            expected_funding_pct=value))

    def test_zero_is_allowed_because_it_is_a_measurement(self):
        # A genuinely zero cost is a finding, not a typo: it must be expressible.
        validate_config(base_config(expected_slippage_pct=0.0, expected_funding_pct=0.0))


class CostInRTests(unittest.TestCase):
    def test_friction_in_r_is_the_ratio_of_fraction_to_stop_distance(self):
        # The identity that makes tight stops expensive: size is set by the fixed risk
        # budget, so the same notional-based fee is a larger slice of R as the stop
        # tightens. Verified against four settled trades (0.243R at a 0.412% stop down
        # to 0.058R at 1.705%).
        fraction, stop_pct = 0.00107, 0.00412
        self.assertAlmostEqual(fraction / stop_pct, 0.2597, places=3)

    def test_the_ratchet_floor_uses_the_same_cost_model(self):
        # Two contradictory cost definitions in one repo is the trap this change
        # removes, so the ratchet's buffer floor must equal estimated_cost_fraction.
        import ratchet
        config = base_config(**CALIBRATED)
        self.assertGreaterEqual(ratchet.DEFAULTS["buffer_pct"],
                                estimated_cost_fraction(config))
        with self.assertRaises(ValueError):
            validate_config(dict(config, profit_ratchet=True,
                                 buffer_pct=estimated_cost_fraction(config) - 0.0001))

    def test_minimum_stop_distance_for_a_friction_budget(self):
        # Actionable rule surfaced by cost_report.py.
        fraction, budget_r = 0.0018, 0.10
        self.assertAlmostEqual(fraction / budget_r, 0.018)


class FrictionCeilingTests(unittest.TestCase):
    """The gate that stops a tight stop from being a friction multiplier.

    Measured on settled trades, a 0.412% stop paid 0.243R in costs while a 1.705% stop
    paid 0.071R, because size follows the risk budget. The ceiling is derived from the
    cost model, so recalibrating costs moves the floor instead of leaving a stale
    hard-coded number behind.
    """

    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"
        self.config = base_config(**CALIBRATED)

    def proposal(self, stop_distance, strength="strong"):
        """`stop_distance` is a FRACTION of entry, built the same way the gate tests it.

        Working in percent and converting on both sides makes the exact-floor case
        hinge on float rounding rather than on the rule.
        """
        entry = 100.0
        stop = entry * (1 - stop_distance)
        return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
                "condition": "A", "symbol": "BTC-USDT-SWAP", "direction": "long",
                "entry_price": entry, "stop_loss": stop, "tp1": entry * 1.15,
                "tp2": entry * 1.25, "leverage": 1, "risk_pct": 0.001,
                "signal_strength": strength, "supporting_evidence": ["x"],
                "counter_evidence": ["y"],
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}

    def errors_for(self, stop_distance, config=None):
        return evaluate(self.proposal(stop_distance), 100.0,
                        config if config is not None else self.config)["errors"]

    def floor(self, config=None):
        config = config if config is not None else self.config
        return estimated_cost_fraction(config) / config["max_friction_r"]

    def test_a_stop_tighter_than_the_floor_is_refused(self):
        # 0.412% is the real stop that paid 0.243R of friction on a live trade.
        self.assertIn("sl_too_tight", self.errors_for(0.00412))

    def test_a_stop_just_under_the_floor_is_refused(self):
        self.assertIn("sl_too_tight", self.errors_for(self.floor() * 0.999))

    def test_a_stop_at_or_above_the_floor_passes(self):
        # The gate compares with a strict `<`, and a stop placed exactly at the floor
        # lands a few ulps below it (0.01799999999999997088 vs 0.01799999999999999864),
        # so "at the floor" is a float knife-edge rather than a meaningful case. Assert
        # the rule with a margin instead of pretending exact equality is expressible.
        self.assertNotIn("sl_too_tight", self.errors_for(self.floor() * 1.001))

    def test_a_wide_stop_passes(self):
        self.assertNotIn("sl_too_tight", self.errors_for(0.02))

    def test_the_floor_follows_the_cost_model(self):
        # A pricier venue must demand a wider stop for the same budget.
        dear = dict(self.config, expected_slippage_pct=0.0025)
        self.assertGreater(self.floor(dear), self.floor())
        self.assertIn("sl_too_tight", self.errors_for(self.floor(), dear))

    def test_a_tighter_budget_raises_the_floor(self):
        strict = dict(self.config, max_friction_r=0.05)
        self.assertNotIn("sl_too_tight", self.errors_for(0.02))
        self.assertIn("sl_too_tight", self.errors_for(0.02, strict))

    def test_a_zero_budget_disables_the_ceiling(self):
        self.assertNotIn("sl_too_tight",
                         self.errors_for(0.001, dict(self.config, max_friction_r=0)))

    def test_the_ceiling_can_reject_while_the_ratio_looks_excellent(self):
        # The point of the rule: a tight stop inflates apparent R:R, because the reward
        # is measured in the same shrunken R. 0.412% scored rr 8.17 and still lost money.
        gate = evaluate(self.proposal(0.00412), 100.0, self.config)
        self.assertGreater(gate["calculated_rr"], 2.0)
        self.assertFalse(gate["ok"])


if __name__ == "__main__":
    unittest.main()
