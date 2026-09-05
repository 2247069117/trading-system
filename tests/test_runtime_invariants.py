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
from executor import Engine
from analytics import summarize
from watchdog import run_once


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

    def test_orphan_exchange_state_trips_halt(self):
        class Exchange:
            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "1"}]
            def pending_orders(self):
                return []
            def algos(self):
                return []
        store = Store(self.root)
        engine = Engine(store, Exchange(), self.config)
        self.assertFalse(engine.reconcile_account())
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_settlement_uses_fill_ids_and_direction(self):
        class Exchange:
            def fills(self, symbol, after=None):
                return [
                    {"clOrdId": "entry", "side": "sell", "fillSz": "2", "fillPx": "100", "fee": "-0.1"},
                    {"clOrdId": "exit", "side": "buy", "fillSz": "2", "fillPx": "90", "fee": "-0.1"},
                ]
            def bills(self, symbol, after=None):
                return [{"type": "8", "balChg": "-0.05"}]
        store = Store(self.root)
        engine = Engine(store, Exchange(), self.config)
        execution = {"id": "c"*32, "proposal_id": self.proposal["proposal_id"], "proposal": dict(self.proposal, direction="short"),
                     "entry_id": "entry", "stop_id": "stop", "entry_order": {"ordId": "entry-order"},
                     "orders": [{"client_id": "exit"}], "entry_at": 1, "created_at": 1, "entry_price": 100,
                     "account_equity": 100, "exit_reason": "tp2"}
        result = engine._settle(execution)
        self.assertAlmostEqual(result["gross_pnl"], 20.0)
        self.assertAlmostEqual(result["net_pnl"], 19.75)
        self.assertEqual(result["settlement_status"], "complete")
        store.close()

    def test_analytics_is_advisory_only(self):
        store = Store(self.root)
        store.put("trade_result", "r1", {"symbol": "BTC-USDT-SWAP", "direction": "long", "strategy_hash": "h", "net_pnl": 2, "mfe_pct": .03, "mae_pct": -.01, "exit_reason": "tp2"})
        report = summarize(store)
        self.assertEqual(report["trades"], 1)
        self.assertTrue(report["policy_change_required"])
        self.assertEqual(report["learning_candidates"], [])
        self.assertEqual(report["groups"][0]["sample_status"], "insufficient")
        self.assertIn("disclaimer", report)
        store.close()

    def test_missing_heartbeat_halts_unattended_runtime(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        result = run_once(self.root)
        self.assertFalse(result["ok"])
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()


if __name__ == "__main__":
    unittest.main()
