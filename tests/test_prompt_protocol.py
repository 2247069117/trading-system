import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from common import digest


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
        self.assertIn("cost = entry*(2*taker_fee_pct+expected_slippage_pct"
                      "+expected_funding_pct)", prompt)
        self.assertIn("rr = (reward-cost)/(risk+cost)", prompt)
        self.assertIn("strong >= 2.0", prompt)
        self.assertIn("medium >= 2.5", prompt)
        self.assertIn("weak >= 3.0", prompt)
        self.assertIn("Always calculate R:R to **tp1**; NEVER use tp2", prompt)

    def test_proposer_respects_the_regime_gate(self):
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("disabled_conditions", prompt)
        self.assertIn("condition_disabled_by_regime", prompt)
        self.assertIn("do not inflate risk_pct", prompt)

    def test_proposer_is_told_the_real_risk_ceiling(self):
        # The prompt must state the ceiling the gate actually enforces. It previously
        # described the regime multiplier as sizing the position down and told the
        # Proposer a proposal at the strength cap was fine - while the gate shrinks the
        # allowance itself, so 18 proposals that were legal against the cap were refused
        # as `risk_budget_exceeded`, the largest single gate error at 34% of all
        # proposals. A prompt carrying a different formula than the gate is a silent
        # throughput leak, so pin the formula, not a paraphrase.
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("min(max_risk_pct", prompt)
        self.assertIn("risk_multiplier", prompt)
        self.assertIn("risk_budget_exceeded", prompt)
        for cap in ("0.005", "0.003", "0.0015"):
            self.assertIn(cap, prompt, "the per-strength cap %s is missing" % cap)

    def test_grid_strategist_prompt_lists_the_contract(self):
        prompt = (self.scripts / "grid_strategist_prompt.md").read_text(encoding="utf-8")
        for field in ("suggestion_id", "action", "upper_pct", "lower_pct", "grid_num",
                      "pilot_capital_usdt", "reasoning", "counter_evidence"):
            self.assertIn(f"`{field}`", prompt)
        self.assertIn("grid_strategy.py context", prompt)
        self.assertIn("grid_strategy.py ingest", prompt)
        self.assertIn("`hold` is a valid", prompt)
        self.assertIn("never place, cancel or size", prompt)
        self.assertIn("--confirm", prompt)

    def test_strategist_prompt_lists_the_contract(self):
        prompt = (self.scripts / "strategist_prompt.md").read_text(encoding="utf-8")
        for field in ("candidate_id", "based_on", "changes", "reasoning", "counter_evidence"):
            self.assertIn(f"`{field}`", prompt)
        self.assertIn("strategist.py context", prompt)
        self.assertIn("strategist.py ingest", prompt)
        self.assertIn("`max_risk_pct`", prompt)
        self.assertIn("replay -> canary", prompt)
        self.assertIn("never place an order", prompt)

    def test_lesson_writer_prompt_lists_the_contract(self):
        prompt = (self.scripts / "lesson_writer_prompt.md").read_text(encoding="utf-8")
        for field in ("schema_version", "lesson_id", "category", "rule_text", "sample_size",
                      "evidence", "ttl_days", "counter_evidence"):
            self.assertIn(f"`{field}`", prompt)
        self.assertIn("lessons.py wake", prompt)
        self.assertIn("lessons.py ingest", prompt)
        self.assertIn("no_lesson", prompt)
        # The prompt must not invite the author to work around the shield.
        self.assertIn("Do not try to phrase around it", prompt)
        self.assertIn("the schema rejects them", prompt)

    def test_lesson_writer_prompt_requires_machine_verifiable_evidence(self):
        """Evidence is execution ids, not prose, and counts are never hand-made.

        A first real lesson wrote prose evidence, miscounted its own evidence set
        ("3 笔 exchange_native_stop" when the count was 2) and cited a
        strategy-issued `circuit_breaker` close as `exchange_flat`. The contract
        now makes the book itself the source of every cited fact.
        """
        prompt = (self.scripts / "lesson_writer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("`execution_id`", prompt)
        self.assertIn("evidence_catalog", prompt)
        self.assertIn("evidence_mechanism_counts", prompt)
        self.assertIn("verbatim", prompt)
        self.assertIn("unverifiable_evidence", prompt)
        # And the liquidation misreading stays explicitly forbidden.
        self.assertIn("liquidation", prompt)
        self.assertIn("forced reduction", prompt)

    def test_lesson_writer_prompt_is_not_part_of_the_strategy_identity(self):
        # Same rule as the other advisory prompts: only proposer_prompt.md is
        # hashed, so this prompt can change without a strategy_version bump.
        import supervisor
        self.assertNotEqual(supervisor.active_prompt_hash(),
                            digest((self.scripts / "lesson_writer_prompt.md").read_text(encoding="utf-8")))

    def test_advisory_prompts_are_not_part_of_the_strategy_identity(self):
        # Only proposer_prompt.md is hashed into the registered identity, so these
        # advisory prompts can change without a strategy_version bump (#19/#22).
        import supervisor
        self.assertEqual(supervisor.active_prompt_hash(),
                         digest((self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")))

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
