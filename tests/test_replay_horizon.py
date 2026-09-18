"""The replay window must follow the policy's holding period, not a fixed number.

`horizon=16` was hardcoded. At the observed 900s scan cadence that is 4.0 hours, while the
policy holds for `close_at_hours=48` and the five settled live trades really ran 0.3h to
48.0h. The window was therefore closing 79% of simulated trades on a truncation the live
system never applies, and reporting the truncation as the strategy's outcome:

    horizon 16  (4h):  gross +0.0162R   horizon-cut exits 79%
    policy      (48h): gross -0.1725R   horizon-cut exits 22%

The truncation was flattering the strategy. These tests pin the derivation so the window
cannot silently decouple from policy again.
"""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import replay


class PolicyHorizonTests(unittest.TestCase):

    def test_the_window_covers_the_holding_period(self):
        config = {"close_at_hours": 48}
        horizon = replay.policy_horizon(config)
        hours = horizon * replay.SNAPSHOT_SECONDS / 3600
        self.assertGreaterEqual(hours, 48.0,
                                "the window truncates trades before the policy closes them")

    def test_a_shorter_holding_period_shortens_the_window(self):
        short = replay.policy_horizon({"close_at_hours": 6})
        long_ = replay.policy_horizon({"close_at_hours": 72})
        self.assertLess(short, long_,
                        "the window must move with close_at_hours, not stay fixed")

    def test_the_window_is_derived_not_written_down(self):
        # 48h at 900s per snapshot is 192 points; the old constant was 16, i.e. 4h.
        self.assertEqual(replay.policy_horizon({"close_at_hours": 48}), 194)
        self.assertAlmostEqual(16 * replay.SNAPSHOT_SECONDS / 3600, 4.0,
                               msg="16 snapshots was only ever 4 hours")

    def test_the_default_matches_the_live_policy(self):
        from common import load_config
        config = load_config()
        horizon = replay.policy_horizon(config)
        hours = horizon * replay.SNAPSHOT_SECONDS / 3600
        self.assertGreaterEqual(hours, config["close_at_hours"],
                                "default replay window is shorter than the live holding period")

    def test_an_absent_key_falls_back_to_the_policy_default(self):
        # `_simulation_config` treats 48h as the policy default; the window must agree.
        self.assertEqual(replay.policy_horizon({}), replay.policy_horizon({"close_at_hours": 48}))

    def test_a_degenerate_horizon_is_still_usable(self):
        for hours in (0, -1):
            self.assertGreaterEqual(replay.policy_horizon({"close_at_hours": hours}), 2)


class EvidenceVersionTests(unittest.TestCase):
    """The window change must invalidate old measurements rather than be shadowed by them."""

    def test_the_evidence_model_version_encodes_the_window_rule(self):
        from strategy_registry import EVIDENCE_MODEL_VERSION
        # 5 supersedes 4: the rig now reads the exit geometry and the entry standard
        # from policy. Model 4's evidence was poisoned for a second reason besides the
        # window - `_candidate` hardcoded the geometry, so no candidate that moved
        # `rr_min_*` could produce different evidence. See strategy_registry.py.
        # 6 supersedes 5: `_simulation_result` reported a PRICE MOVE, so `score()` summed
        # quantities that differ by ~1900x between ETH and XRP and called the ratio a
        # profit factor. Evidence is now in R. Model 5's evidence is not comparable.
        # 7 supersedes 6: the rig now applies the regime gate, so a candidate that bars a
        # template (`disabled_conditions`) produces its OWN evidence. Model 6 scored the
        # trades the gate would refuse, so such a candidate scored exactly like the
        # incumbent - an unverifiable change, like model 4's hardcoded geometry.
        self.assertEqual(EVIDENCE_MODEL_VERSION, "execution-model-7")

    def test_the_registry_filters_evidence_by_model_version(self):
        # `_strategy_evidence` keeps only records whose simulation_version matches, and
        # `replay` never overwrites an existing shadow_id. So if the version had not moved,
        # every freshly computed (correct-horizon) result would have been discarded in
        # favour of the stale 4h record it collided with.
        import inspect
        import strategy_registry
        source = inspect.getsource(strategy_registry._strategy_evidence)
        self.assertIn("simulation_version", source)


if __name__ == "__main__":
    unittest.main()
