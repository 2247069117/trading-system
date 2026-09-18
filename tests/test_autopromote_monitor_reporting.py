"""The monitor must report a stall ONCE, and never dress a failure up as progress.

Two separate defects are pinned here, both of which made a dead candidate look healthy:

  1. `prepare` output of `0 -> 0 条` was printed by the `prepared` loop, so a candidate that
     could never mint evidence reported as if it had. `baseline-14` did this every six hours
     for sixteen runs.
  2. `prep_error` was assigned and never read, so a failing evidence step was silent unless
     `decide` happened to fail too.

And the follow-on: a stall that has already been diagnosed must NOT be reprinted, because the
job cannot fix it and a repeating line trains the reader to ignore the channel.
"""
import importlib
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cron"))
sys.path.insert(0, str(ROOT / "scripts"))


def load(policy, prepare_result, decision_result, prep_fail=None):
    """Run the monitor's main() with the repo commands stubbed out."""
    module = importlib.import_module("autopromote_monitor")
    calls = []

    def fake_run(args):
        calls.append(args)
        if args[0] == "prepare":
            return prepare_result, prep_fail
        if args[0] == "decide":
            return decision_result, None
        return {"applied": False}, None

    output = io.StringIO()
    with mock.patch.object(module, "policy", lambda: policy), \
            mock.patch.object(module, "run", fake_run), \
            redirect_stdout(output):
        code = module.main()
    return code, output.getvalue(), calls


NONE = {"action": "none", "reason": "no candidate cleared its evidence gate"}


class StallReportingTests(unittest.TestCase):
    def test_a_newly_diagnosed_stall_is_reported_with_its_reason(self):
        prepared = {"prepared": [], "stalled": [
            {"version": "baseline-14", "reason": "invalid candidate config: self-locking "
             "entry standard - tp1_r_mult=1.5 yields net R:R 1.2727", "permanent": True}]}
        code, out, _ = load({"auto_promote_enabled": True, "execute": True}, prepared, NONE)
        self.assertEqual(code, 0)
        self.assertIn("baseline-14", out)
        self.assertIn("self-locking", out, "the cause must be named, not just the failure")
        self.assertIn("retire", out, "a permanent stall must say what to do about it")

    def test_an_already_recorded_stall_is_not_reprinted(self):
        """A condition the job cannot fix must not repeat every tick."""
        prepared = {"prepared": [], "stalled": [
            {"version": "baseline-14", "reason": "invalid candidate config: self-locking",
             "permanent": True, "already_recorded": True, "at": "2026-09-18T00:01:00+00:00"}]}
        code, out, _ = load({"auto_promote_enabled": True, "execute": True}, prepared, NONE)
        self.assertEqual(code, 0)
        self.assertEqual(out, "", "a recorded stall must cost nothing on later ticks")

    def test_zero_mint_evidence_is_never_reported_as_generated_evidence(self):
        prepared = {"prepared": [], "stalled": [
            {"version": "baseline-14", "reason": "self-locking entry standard",
             "permanent": True}]}
        code, out, _ = load({"auto_promote_enabled": True}, prepared, NONE)
        self.assertNotIn("已为候选", out,
                         "a zero-mint replay is not evidence generation: %r" % out)

    def test_a_failed_prepare_is_surfaced(self):
        code, out, _ = load({"auto_promote_enabled": True}, None, NONE,
                            prep_fail="boom: replay exploded")
        self.assertEqual(code, 0)
        self.assertIn("boom", out, "a failing evidence step must not be silent: %r" % out)

    def test_evidence_generated_is_still_reported(self):
        """The success path keeps its one line - the fix must not silence real progress."""
        prepared = {"prepared": [{"version": "baseline-17", "evidence_before": 0,
                                  "shadow_results": 1620, "eligible": False}]}
        code, out, _ = load({"auto_promote_enabled": True}, prepared, NONE)
        self.assertEqual(code, 0)
        self.assertIn("baseline-17", out)
        self.assertIn("1620", out)


if __name__ == "__main__":
    unittest.main()
