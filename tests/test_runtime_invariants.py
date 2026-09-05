import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from common import Store, digest
from risk_gate import evaluate


class RuntimeInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.config = {
            "version": 2, "mode": "demo", "symbols": ["BTC-USDT-SWAP"],
            "max_leverage": 3, "max_risk_pct": .005, "max_entry_deviation_pct": .005,
            "taker_fee_pct": .0006, "funding_reserve_pct": .002,
            "allow_weak_signals": False, "proposal_ttl_seconds": 900,
            "snapshot_ttl_seconds": 300,
        }
        self.proposal = {
            "schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
            "created_at": datetime.now(timezone.utc).isoformat(), "symbol": "BTC-USDT-SWAP",
            "direction": "long", "condition": "A", "signal_strength": "strong",
            "entry_price": 100.0, "stop_loss": 90.0, "tp1": 125.0, "tp2": 130.0,
            "leverage": 2, "risk_pct": .002, "supporting_evidence": ["x"],
            "counter_evidence": ["y"],
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_risk_gate_uses_proposal_entry_for_rr(self):
        result = evaluate(self.proposal, current_price=100.2, config=self.config)
        self.assertTrue(result["ok"])
        self.assertGreater(result["calculated_rr"], 2.3)

    def test_store_rejects_duplicate_immutable_object(self):
        store = Store(self.root)
        store.put("proposal", self.proposal["proposal_id"], self.proposal, immutable=True)
        with self.assertRaises(Exception):
            store.put("proposal", self.proposal["proposal_id"], self.proposal, immutable=True)
        store.close()


if __name__ == "__main__":
    unittest.main()
