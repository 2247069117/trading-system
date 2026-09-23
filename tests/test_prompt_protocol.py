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

    def test_proposer_points_at_the_checker_for_rr(self):
        # This test used to assert the R:R formula was pasted into the prompt - i.e. it
        # required the very duplication that drifted three times. Now the prompt must
        # route the decision to `proposal_check.py`, and may only restate the parts that
        # cannot drift because they are in the contract, not in policy: the target is
        # tp1 (never tp2) and the thresholds come from the checker.
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("python scripts/proposal_check.py", prompt)
        self.assertIn("rr_threshold", prompt)
        self.assertIn("NEVER tp2", prompt)

    def test_proposer_respects_the_regime_gate(self):
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("disabled_conditions", prompt)
        self.assertIn("condition_disabled_by_regime", prompt)
        self.assertIn("inflate risk_pct", prompt)

    def test_the_prompt_defers_arithmetic_to_the_checker(self):
        # The arithmetic must live in code, not in the prompt. Three separate drifts came
        # from the prompt hand-mirroring gate rules (the cost formula, the risk ceiling,
        # the ATR floor), and one had even been pinned by a test asserting the WRONG
        # wording. So require the prompt to call the real gate, and require it not to
        # re-inline the numbers that drift.
        prompt = (self.scripts / "proposer_prompt.md").read_text(encoding="utf-8")
        self.assertIn("proposal_check.py", prompt)
        self.assertIn("ok: true", prompt)
        self.assertIn("state/tmp/", prompt)
        for inlined in ("0.0015", "2*taker_fee_pct", "min(max_risk_pct"):
            self.assertNotIn(inlined, prompt,
                             "the prompt re-inlined %r, which will drift from the gate"
                             % inlined)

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

    def test_verifier_writes_the_verdict_before_it_recomputes_anything(self):
        # The review window is wall clock and one model turn eats most of it. Past
        # fixes kept moving budget around without fixing the order: the 2026-09-15
        # wording ("Cap the checking at two turns") let the verdict arrive a turn
        # late (2026-09-21: proposal 40b9e45a wrote at +200s against a 180s window
        # and was quarantined as "no live review"), and the 2026-09-21 fix that made
        # the recompute the very next action still failed on 2026-09-23: proposal
        # 5fadb552 was reaped as `review_timeout` (12th instance) after a single
        # 587.6s model turn was spent deliberating instead of writing. So the order
        # is write-first: the file must be on disk before any recompute, and the
        # recompute is capped at one call AFTER it.
        prompt = (self.scripts / "verifier_prompt.md").read_text(encoding="utf-8")
        write_first = prompt.index("Write the verdict first, before any other work.")
        self.assertIn("very next action after `review` returns", prompt)
        self.assertIn("write the verdict immediately from `gate.calculated_rr`", prompt)
        self.assertIn("A run that ends with no verdict file on disk for a live review "
                      "is a FAILED run", prompt)
        recompute = prompt.index("one single `terminal` call recomputing R:R")
        self.assertLess(write_first, recompute)
        self.assertIn("overwrite that same file (same review_id)", prompt)
        self.assertNotIn("two turns", prompt)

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
