import unittest
from pathlib import Path


class PromptProtocolTests(unittest.TestCase):
    def setUp(self):
        self.scripts = Path(__file__).parents[1] / "scripts"

    def test_proposer_scans_before_writing_a_proposal(self):
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        scan = prompt.index("python scripts/supervisor.py scan")
        write = prompt.index("write exactly one immutable proposal file")
        self.assertLess(scan, write)
        self.assertIn("never invent an ID, reuse an older snapshot", prompt)
        self.assertIn("including no `*_skipped.json` diagnostics", prompt)

    def test_proposer_lists_net_rr_formula_and_thresholds(self):
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("risk = s*(entry-stop_loss)", prompt)
        self.assertIn("reward = s*(tp1-entry)", prompt)
        self.assertIn("cost = entry*(2*taker_fee_pct+funding_reserve_pct)", prompt)
        self.assertIn("rr = (reward-cost)/(risk+cost)", prompt)
        self.assertIn("strong >= 2.0", prompt)
        self.assertIn("medium >= 2.5", prompt)
        self.assertIn("weak >= 3.0", prompt)
        self.assertIn("Always calculate R:R to **tp1**; NEVER use tp2", prompt)

    def test_proposer_respects_the_regime_gate(self):
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("disabled_conditions", prompt)
        self.assertIn("condition_disabled_by_regime", prompt)
        self.assertIn("never inflate `risk_pct`", prompt)

    def test_verifier_opens_review_before_writing_a_verdict(self):
        prompt = (self.scripts / "verifier_prompt.md").read_text(encoding="utf-8")
        review = prompt.index("python scripts/supervisor.py review <proposal_id>")
        write = prompt.index("write one immutable verdict under verdicts/")
        self.assertLess(review, write)
        self.assertIn("exact `proposal_hash` and `review_id` returned by this review", prompt)
        self.assertIn("write no verdict", prompt)

    def test_verifier_lists_reason_code_contract(self):
        prompt = (self.scripts / "verifier_prompt.md").read_text(encoding="utf-8")
        for code in (
            "evidence_insufficient",
            "technical_invalid",
            "risk_unacceptable",
            "data_unavailable",
            "timeout",
            "no_objection",
        ):
            self.assertIn(f"`{code}`", prompt)
        self.assertIn('reason_codes` MUST be exactly `["no_objection"]`', prompt)
        self.assertIn("never use `no_objection`", prompt)


if __name__ == "__main__":
    unittest.main()
