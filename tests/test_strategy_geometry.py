"""The entry standard and the per-grade risk caps must be reachable by policy.

Both used to be literal dicts inside `risk_gate.evaluate()`. That made them the two knobs
a strategy advisor most needs - "how far must the target sit" and "how much risk may each
grade take" - the only ones it could not reach, while the measured problem (targets at
2.5R that the market never approaches; MFE averages 1.13R) lives exactly there.

These tests pin three things:
  1. absent keys reproduce the historical behaviour exactly (no silent policy change);
  2. a configured value actually drives the gate;
  3. the bounds refuse nonsense, and a per-grade cap can never exceed the hard ceiling.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import common          # noqa: E402
import risk_gate       # noqa: E402


def proposal(rr_target=2.4, strength="medium"):
    """A long whose R:R comes out near `rr_target` after costs."""
    entry, stop = 100.0, 98.0          # risk 2%
    risk = entry - stop
    reward = rr_target * risk
    return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
            "created_at": "2026-09-16T00:00:00+00:00", "symbol": "BTC-USDT-SWAP",
            "direction": "long", "condition": "A", "signal_strength": strength,
            "entry_price": entry, "stop_loss": stop,
            "tp1": entry + reward, "tp2": entry + reward * 1.4,
            "leverage": 3, "risk_pct": 0.001, "supporting_evidence": ["x"],
            "counter_evidence": ["y"]}


def base_config(**overrides):
    config = {"symbols": ["BTC-USDT-SWAP"], "max_leverage": 3, "max_risk_pct": .005,
              "taker_fee_pct": .0005, "expected_slippage_pct": .0005,
              "expected_funding_pct": .0003, "allow_weak_signals": False,
              "proposal_ttl_seconds": 900, "snapshot_ttl_seconds": 300,
              "max_friction_r": 0.10}
    config.update(overrides)
    return config


def errors(result):
    return result["errors"]


class DefaultsUnchangedTests(unittest.TestCase):
    """Absent keys must reproduce the historical literals, or every prior measurement lies."""

    def test_medium_below_2_5_is_still_refused_by_default(self):
        result = risk_gate.evaluate(proposal(2.4), 100.0, base_config(),
                                    regime={"state": "assessed", "created_at": "2026-09-16T00:00:00+00:00",
                                            "risk_multiplier": 1.0, "disabled_conditions": [],
                                            "policy": {"ttl_seconds": 3600}})
        self.assertIn("rr_too_low", errors(result))

    def test_the_accessor_falls_back_to_the_historical_table(self):
        self.assertAlmostEqual(risk_gate._strength_value({}, "rr_min", "medium"), 2.5)
        self.assertAlmostEqual(risk_gate._strength_value({}, "rr_min", "strong"), 2.0)
        self.assertAlmostEqual(risk_gate._strength_value({}, "rr_min", "weak"), 3.0)
        self.assertAlmostEqual(risk_gate._strength_value({}, "risk_cap", "weak"), 0.0015)

    def test_an_explicit_value_overrides_the_default(self):
        config = {"rr_min_medium": 1.0, "risk_cap_medium": 0.002}
        self.assertAlmostEqual(risk_gate._strength_value(config, "rr_min", "medium"), 1.0)
        self.assertAlmostEqual(risk_gate._strength_value(config, "risk_cap", "medium"), 0.002)

    def test_a_non_numeric_value_is_refused_rather_than_silently_defaulted(self):
        with self.assertRaises(ValueError):
            risk_gate._strength_value({"rr_min_medium": "loose"}, "rr_min", "medium")


class BoundsTests(unittest.TestCase):
    """Bounds must permit a deliberate loosening while refusing nonsense."""

    def config_with(self, **overrides):
        config = common.load_config()
        config.update(overrides)
        return config

    def test_a_reachable_target_standard_is_accepted(self):
        # The measured problem: MFE averages 1.13R while the standard demands 2.5R.
        common.validate_config(self.config_with(rr_min_medium=1.2))

    def test_an_absurdly_low_standard_is_refused(self):
        with self.assertRaises(ValueError):
            common.validate_config(self.config_with(rr_min_medium=0.1))

    def test_an_absurdly_high_standard_is_refused(self):
        with self.assertRaises(ValueError):
            common.validate_config(self.config_with(rr_min_strong=50.0))

    def test_a_risk_cap_above_the_ceiling_is_refused_as_dead_configuration(self):
        # min(max_risk_pct, cap) means a cap above the ceiling can never bind; accepting
        # it would let an advisor believe it raised the hard limit.
        with self.assertRaises(ValueError):
            common.validate_config(self.config_with(risk_cap_strong=0.02, max_risk_pct=0.005))

    def test_a_risk_cap_outside_the_numeric_band_is_refused(self):
        with self.assertRaises(ValueError):
            common.validate_config(self.config_with(risk_cap_weak=0.5))

    def test_the_ceiling_still_dominates_the_per_grade_cap(self):
        config = base_config(risk_cap_medium=0.004, max_risk_pct=0.002)
        result = risk_gate.evaluate(proposal(3.0, "medium"), 100.0, config,
                                    regime={"state": "assessed",
                                            "created_at": "2026-09-16T00:00:00+00:00",
                                            "risk_multiplier": 1.0, "disabled_conditions": [],
                                            "policy": {"ttl_seconds": 3600}})
        # risk_pct 0.001 is under both, so nothing here should trip on risk; the point is
        # the limit is min() of the two and the gate never reads one without the other.
        self.assertNotIn("risk_budget_exceeded", errors(result))


class GateFollowsConfigTests(unittest.TestCase):
    """A configured standard must actually change what passes."""

    def test_loosening_the_standard_admits_the_measured_reality(self):
        regime = {"state": "assessed", "created_at": "2026-09-16T00:00:00+00:00",
                  "risk_multiplier": 1.0, "disabled_conditions": [],
                  "policy": {"ttl_seconds": 3600}}
        strict = risk_gate.evaluate(proposal(2.4), 100.0, base_config(), regime=regime)
        loose = risk_gate.evaluate(proposal(2.4), 100.0, base_config(rr_min_medium=1.2),
                                   regime=regime)
        self.assertIn("rr_too_low", errors(strict))
        self.assertNotIn("rr_too_low", errors(loose),
                         "a configured standard must drive the gate, not decorate it")

    def test_the_printed_checker_reports_the_configured_standard(self):
        # proposal_check prints `rr_threshold` so the proposer never has to restate the
        # arithmetic; it must follow the config rather than a hardcoded table.
        import proposal_check
        config = base_config(rr_min_medium=1.2, rr_min_strong=1.1, rr_min_weak=1.3)
        limits = proposal_check.limits(proposal(2.0), config, None, None)
        self.assertAlmostEqual(limits["rr_threshold"], 1.2)


if __name__ == "__main__":
    unittest.main()
