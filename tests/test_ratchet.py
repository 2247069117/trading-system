"""The profit ratchet: arithmetic, monotonicity and config guards.

The ladder lives in `ratchet.py` as pure functions and is used by `replay.py` as a
**measurement rig for exit rules**. It is not wired into the executor: it was
implemented there, measured, and reverted, because on this book a tightening stop
sells the payoff tail that pays (see README_HERMES.md item 16). These tests pin the
properties that survive that decision, not the happy path:

- monotonicity: no stage and no input may move the stop away from price;
- the plan's sizing contract: the risk a position was sized from cannot grow, so a
  ladder level looser than the plan stop is ignored rather than adopted;
- config validity: a trigger that would move the stop immediately, or inverted
  thresholds, are refused before a policy carrying them can be loaded.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
import ratchet
from common import validate_config
from support import base_config, clear_env, restore_env

THRESHOLDS = {"profit_ratchet": True, "breakeven_r": 0.8, "lock_r": 1.5,
              "lock_profit_r": 0.6, "buffer_pct": 0.0018}


class RatchetArithmeticTests(unittest.TestCase):
    """Pure ladder arithmetic: the levels, the stages and the monotonicity rule."""

    def test_stages_follow_the_peak_in_r(self):
        self.assertEqual(ratchet.stage_for(0.0, THRESHOLDS), 0)
        self.assertEqual(ratchet.stage_for(0.79, THRESHOLDS), 0)
        self.assertEqual(ratchet.stage_for(0.8, THRESHOLDS), 1)
        self.assertEqual(ratchet.stage_for(1.49, THRESHOLDS), 1)
        self.assertEqual(ratchet.stage_for(1.5, THRESHOLDS), 2)

    def test_no_stage_below_the_first_trigger(self):
        self.assertIsNone(ratchet.locked_level("long", 100, 10, 0.5, THRESHOLDS))

    def test_stage_one_parks_above_entry_on_the_cost_side(self):
        # Long entry 100, risk 10; stage 1 pays the round-trip buffer, not the entry.
        self.assertAlmostEqual(ratchet.locked_level("long", 100, 10, 0.8, THRESHOLDS),
                               100 + 100 * THRESHOLDS["buffer_pct"])
        # Short entry 100, risk 10; stage 1 sits BELOW entry (profit for a short).
        self.assertAlmostEqual(ratchet.locked_level("short", 100, 10, 0.8, THRESHOLDS),
                               100 - 100 * THRESHOLDS["buffer_pct"])

    def test_default_buffer_clears_the_modelled_round_trip(self):
        # The shipped default must not be a "breakeven" level that is really a loss.
        # Cost model: taker_fee_pct*2 + slippage_pct*2 = 0.0052.
        self.assertGreaterEqual(ratchet.DEFAULTS["buffer_pct"], 0.0018)

    def test_stage_two_locks_profit_in_r(self):
        self.assertAlmostEqual(ratchet.locked_level("long", 100, 10, 1.5, THRESHOLDS), 106.0)
        self.assertAlmostEqual(ratchet.locked_level("short", 100, 10, 1.5, THRESHOLDS), 94.0)

    def test_effective_stop_never_loosens(self):
        # A stage-1 level that lands below the plan stop must be ignored for a long,
        # otherwise enabling the ladder would WIDEN risk on a tight plan.
        self.assertEqual(ratchet.effective_stop("long", 100.5, 100.2), 100.5)
        self.assertEqual(ratchet.effective_stop("long", 90, 100.2), 100.2)
        # Mirror for a short: protection is the LOWER of the two.
        self.assertEqual(ratchet.effective_stop("short", 99.5, 100.2), 99.5)
        self.assertEqual(ratchet.effective_stop("short", 110, 100.2), 100.2)

    def test_effective_stop_without_a_ladder_level_is_the_plan_stop(self):
        self.assertEqual(ratchet.effective_stop("long", 90, None), 90.0)

    def test_zero_risk_is_refused_rather_than_divided(self):
        self.assertIsNone(ratchet.locked_level("long", 100, 0, 5.0, THRESHOLDS))

    def test_is_tighter_treats_an_equal_level_as_no_change(self):
        # Equal levels must not be "tighter", or every tick would cancel and
        # re-place the stop, paying a naked window for nothing.
        self.assertFalse(ratchet.is_tighter("long", 100, 100))
        self.assertTrue(ratchet.is_tighter("long", 101, 100))
        self.assertFalse(ratchet.is_tighter("short", 100, 100))
        self.assertTrue(ratchet.is_tighter("short", 99, 100))

    def test_defaults_are_off_and_alias_keys_still_work(self):
        self.assertFalse(ratchet.rules({})["breakeven_r"] != 0.8)
        legacy = ratchet.rules({"ratchet_breakeven_r": 1.0, "ratchet_lock_r": 2.0})
        self.assertEqual(legacy["breakeven_r"], 1.0)
        self.assertEqual(legacy["lock_r"], 2.0)

    def test_canonical_keys_win_over_legacy_aliases(self):
        value = ratchet.rules({"breakeven_r": 0.5, "ratchet_breakeven_r": 9.0})
        self.assertEqual(value["breakeven_r"], 0.5)


class RatchetConfigTests(unittest.TestCase):
    """The ladder is opt-in, and a broken configuration is refused outright."""

    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"

    def test_disabled_config_needs_no_ratchet_keys(self):
        config = base_config()
        self.assertNotIn("profit_ratchet", config)
        validate_config(config)

    def test_enabled_config_accepts_the_documented_defaults(self):
        validate_config(base_config(**THRESHOLDS))

    def test_non_boolean_switch_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet="yes"))

    def test_inverted_thresholds_are_refused(self):
        # lock_r below breakeven_r would make stage 2 unreachable and park the stop
        # at a level the first trigger never earned.
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, breakeven_r=2.0, lock_r=1.0))

    def test_zero_breakeven_would_move_the_stop_at_once_and_is_refused(self):
        # A zero trigger places the stop at the entry buffer on the very first tick,
        # so ordinary noise would close the trade the plan just opened.
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, breakeven_r=0, lock_r=1.5))

    def test_negative_lock_profit_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, lock_profit_r=-0.5))

    def test_oversized_buffer_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, buffer_pct=0.5))

    def test_buffer_below_the_round_trip_is_refused(self):
        # The measured failure: a 0.002 buffer against a 0.0052 round trip made every
        # stage-1 exit a guaranteed net loss (0 of 151 were wins). A "breakeven" stop
        # that cannot clear costs is a loss-taking stop, so it is refused outright.
        # The floor now follows the calibrated model, so 0.0005 is far below it.
        with self.assertRaises(ValueError) as caught:
            validate_config(base_config(profit_ratchet=True, buffer_pct=0.0005))
        self.assertIn("round-trip", str(caught.exception))

    def test_the_guard_follows_the_configured_costs(self):
        # The floor is derived from the config's own cost model, not hard-coded: a
        # pricier venue must demand a wider buffer for the same rule.
        validate_config(base_config(profit_ratchet=True, buffer_pct=0.0053))
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, buffer_pct=0.0019,
                                        expected_funding_pct=0.004))


if __name__ == "__main__":
    unittest.main()
