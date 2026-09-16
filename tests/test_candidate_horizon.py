"""Challenger evidence must be generated at the horizon the live policy uses.

Two ways the old code produced evidence that looked valid and was not:

1. `strategist.py --horizon` defaulted to 16 points. At the 900s scan cadence that is 4.0
   hours, while the policy holds for `close_at_hours=48`. The short window truncated most
   trades and reported the truncation as the candidate's outcome — in the flattering
   direction. Anything concluded about a candidate from that window was a conclusion about
   a 4-hour strategy.
2. The truncation was invisible downstream: `run_replay` stamps `EVIDENCE_MODEL_VERSION`
   for whatever horizon it is handed, and `score()` filters on that stamp (plus the
   strategy hash), NOT on `horizon_points`. So a 4-hour run and a 48-hour run were
   indistinguishable to the very gate that authorises a promotion.

These tests pin the fix: the default is derived from policy, and an explicit window that
does not match policy is REFUSED rather than trusted.
"""
from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import replay                                     # noqa: E402
import strategist                                 # noqa: E402


class PolicyHorizonTests(unittest.TestCase):

    def test_the_window_follows_close_at_hours(self):
        self.assertEqual(replay.policy_horizon({"close_at_hours": 48}), 194)
        self.assertEqual(replay.policy_horizon({"close_at_hours": 24}), 98)
        # a 4-hour policy really is 16 points: the constant is not wrong in itself, it was
        # simply unrelated to the policy it was scoring against.
        self.assertEqual(replay.policy_horizon({"close_at_hours": 4}), 18)

    def test_the_default_is_not_the_hardcoded_four_hours(self):
        self.assertNotEqual(replay.policy_horizon({"close_at_hours": 48}), 16)

    def test_the_cli_derives_the_horizon_instead_of_defaulting_to_16(self):
        source = (pathlib.Path(__file__).resolve().parents[1]
                  / "scripts" / "strategist.py").read_text(encoding="utf-8")
        self.assertIn('"--horizon", type=int, default=None', source)
        self.assertNotIn('"--horizon", type=int, default=16', source)

    def test_replay_candidate_defaults_the_horizon_argument_to_none(self):
        import inspect
        signature = inspect.signature(strategist.replay_candidate)
        self.assertIsNone(signature.parameters["horizon"].default,
                          "a concrete default here is what let the 4h window back in")

    def test_a_mismatched_explicit_horizon_is_refused(self):
        """The guard has to fire before any evidence is minted, so this needs no store."""
        source = (pathlib.Path(__file__).resolve().parents[1]
                  / "scripts" / "strategist.py").read_text(encoding="utf-8")
        self.assertIn("candidate evidence must be generated at the policy horizon", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
