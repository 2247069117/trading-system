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

    def test_verifier_opens_review_before_writing_a_verdict(self):
        prompt = (self.scripts / "verifier_prompt.md").read_text(encoding="utf-8")
        review = prompt.index("python scripts/supervisor.py review <proposal_id>")
        write = prompt.index("write one immutable verdict under verdicts/")
        self.assertLess(review, write)
        self.assertIn("exact `proposal_hash` and `review_id` returned by this review", prompt)
        self.assertIn("write no verdict", prompt)


if __name__ == "__main__":
    unittest.main()
