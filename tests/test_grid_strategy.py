import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, digest, utcnow
from grid import DEFAULT_POLICY, OVERLAY_FIELDS, effective_policy, overlay, plan, validate
from regime import DEFAULT_POLICY as REGIME_POLICY
from support import clear_env, restore_env
import grid_strategy


class GridExchange:
    def __init__(self, price=60000.0, equity=131.0, available=131.0, grids=None):
        self.price = price
        self.equity = equity
        self.available = available
        self.grids = list(grids or [])

    def instruments(self, inst_type="SWAP"):
        return [{"instId": "BTC-USDT", "state": "live", "tickSz": "0.1",
                 "lotSz": "0.00000001", "minSz": "0.00001"}]

    def ticker(self, symbol):
        return {"instId": symbol, "ts": str(int(time.time() * 1000)),
                "bidPx": str(self.price - 0.5), "askPx": str(self.price + 0.5),
                "last": str(self.price)}

    def account(self):
        return {"equity": self.equity, "available": self.available}

    def grid_pending(self, algo_ord_type, inst_id=None):
        return list(self.grids)


def regime_record(label, age=0.0):
    created = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
    return {"schema_version": 1, "created_at": created, "state": "assessed", "label": label,
            "risk_multiplier": 0.75, "disabled_conditions": [], "metrics": {}, "errors": [],
            "policy": {**REGIME_POLICY, "ttl_seconds": 3600}}


class GridStrategistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        self.config = {"mode": "demo", "max_spread_pct": 0.001}
        self.base = validate({**DEFAULT_POLICY, "enabled": True, "strategist_enabled": True,
                              "open_regimes": ["choppy"],
                              "close_regimes": ["trending", "high_volatility"]})
        self.counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def store(self, regime="choppy", age=0.0):
        self.counter += 1
        root = self.root / ("store%d" % self.counter)
        root.mkdir()
        store = Store(root)
        store.put("regime", "latest", regime_record(regime, age))
        return store

    def suggestion(self, **overrides):
        value = {"schema_version": 1, "suggestion_id": "a" * 32,
                 "created_at": datetime.now(timezone.utc).isoformat(),
                 "symbol": "BTC-USDT", "action": "open",
                 "upper_pct": 0.05, "lower_pct": 0.05, "grid_num": 12,
                 "pilot_capital_usdt": 20.0,
                 "reasoning": "横盘区间收窄，降低格数",
                 "counter_evidence": ["区间可能被单边突破"]}
        value.update(overrides)
        return value

    def test_wake_is_silent_when_the_gate_is_not_open(self):
        store = self.store(regime="trending")
        result = grid_strategy.wake(store, GridExchange(), self.config, self.base)
        self.assertFalse(result["wake"])
        self.assertIsNone(result["context"])
        self.assertIn("not an open regime", result["reason"])
        store.close()

    def test_wake_returns_context_when_the_gate_is_open(self):
        store = self.store(regime="choppy")
        result = grid_strategy.wake(store, GridExchange(), self.config, self.base)
        self.assertTrue(result["wake"])
        self.assertEqual(result["context"]["market"]["symbol"], "BTC-USDT")
        self.assertIn("policy", result["context"])
        self.assertIn("v2", result["context"])
        self.assertEqual(result["context"]["strategist_prompt_hash"],
                         grid_strategy.prompt_hash())
        store.close()

    def test_wake_skips_when_a_fresh_overlay_exists(self):
        store = self.store(regime="choppy")
        exchange = GridExchange()
        record = grid_strategy.ingest(store, exchange, self.config, self.base, self.suggestion())
        self.assertEqual(record["state"], "accepted")
        result = grid_strategy.wake(store, exchange, self.config, self.base)
        self.assertFalse(result["wake"])
        self.assertIn("overlay already exists", result["reason"])
        store.close()

    def test_ingest_rejects_when_the_gate_is_not_open(self):
        store = self.store(regime="high_volatility")
        record = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                      self.suggestion())
        self.assertEqual(record["state"], "rejected")
        self.assertEqual(record["rejection"], "gate_hold")
        self.assertIsNone(store.get("grid_overlay", "latest"))
        store.close()

    def test_ingest_accepts_and_seals_a_bounded_overlay(self):
        store = self.store(regime="choppy")
        record = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                      self.suggestion(pilot_capital_usdt=50.0))
        self.assertEqual(record["state"], "accepted")
        # Capital is clamped to the operator ceiling, never raised.
        self.assertEqual(self.base["max_capital_usdt"], 30.0)
        self.assertEqual(record["params"]["pilot_capital_usdt"], self.base["max_capital_usdt"])
        sealed = store.get("grid_overlay", "latest")
        self.assertEqual(sealed["base_policy_hash"], digest(self.base))
        self.assertEqual(sealed["suggestion_id"], "a" * 32)
        self.assertEqual(len(store.events("grid_overlay")), 1)
        store.close()

    def test_ingest_rejects_a_symbol_mismatch(self):
        store = self.store(regime="choppy")
        with self.assertRaisesRegex(ValueError, "symbol"):
            grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                 self.suggestion(symbol="ETH-USDT"))
        store.close()

    def test_ingest_rejects_malformed_output_without_crashing(self):
        store = self.store(regime="choppy")
        record = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                      {"schema_version": 1, "action": "open", "extra": 1})
        self.assertEqual(record["state"], "rejected")
        self.assertIn("invalid_schema", record["rejection"])
        self.assertIsNone(store.get("grid_overlay", "latest"))
        store.close()

    def test_hold_suggestion_never_seals_an_overlay(self):
        store = self.store(regime="choppy")
        record = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                      self.suggestion(action="hold"))
        self.assertEqual(record["state"], "accepted_hold")
        self.assertIsNone(store.get("grid_overlay", "latest"))
        store.close()

    def test_overlay_is_ignored_when_the_strategist_is_disabled(self):
        store = self.store(regime="choppy")
        grid_strategy.ingest(store, GridExchange(), self.config, self.base, self.suggestion())
        disabled = {**self.base, "strategist_enabled": False}
        self.assertIsNone(overlay(store, disabled))
        merged, suggestion_id = effective_policy(disabled, overlay(store, disabled))
        self.assertIsNone(suggestion_id)
        self.assertEqual(merged["grid_num"], disabled["grid_num"])
        store.close()

    def test_overlay_applies_only_the_tunable_fields(self):
        store = self.store(regime="choppy")
        grid_strategy.ingest(store, GridExchange(), self.config, self.base, self.suggestion())
        record = overlay(store, self.base)
        merged, suggestion_id = effective_policy(self.base, record)
        self.assertEqual(suggestion_id, "a" * 32)
        self.assertEqual(merged["upper_pct"], 0.05)
        self.assertEqual(merged["grid_num"], 12)
        self.assertEqual(merged["pilot_capital_usdt"], 20.0)
        for field in ("enabled", "open_regimes", "close_regimes", "max_capital_usdt",
                      "require_v2_flat", "stop_type", "symbol", "algo_ord_type"):
            self.assertEqual(merged[field], self.base[field])
        self.assertEqual(sorted(OVERLAY_FIELDS),
                         ["grid_num", "lower_pct", "pilot_capital_usdt", "upper_pct"])
        store.close()

    def test_plan_uses_the_overlay_for_the_next_order(self):
        store = self.store(regime="choppy")
        grid_strategy.ingest(store, GridExchange(), self.config, self.base, self.suggestion())
        result = plan(store, GridExchange(), self.config, self.base)
        self.assertEqual(result["action"], "open")
        self.assertEqual(result["suggestion_id"], "a" * 32)
        self.assertEqual(result["request"]["body"]["gridNum"], "12")
        self.assertEqual(result["request"]["body"]["quoteSz"], "20.0")
        store.close()

    def test_overlay_expires_and_policy_changes_invalidate_it(self):
        store = self.store(regime="choppy")
        grid_strategy.ingest(store, GridExchange(), self.config, self.base, self.suggestion())
        future = time.time() + self.base["strategist_ttl_seconds"] + 1
        self.assertIsNone(overlay(store, self.base, future))
        changed = validate({**self.base, "grid_num": 30})
        self.assertIsNone(overlay(store, changed))
        store.close()

    def test_ingest_is_idempotent_and_archives_the_file(self):
        path = self.root / "candidates" / "grid-a.json"
        path.parent.mkdir()
        path.write_text(json.dumps(self.suggestion()))
        store = self.store(regime="choppy")
        first = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                     self.suggestion(), source="grid-a.json",
                                     source_path=str(path))
        self.assertEqual(first["state"], "accepted")
        self.assertIn("archive/inbox/", first["archived"])
        self.assertFalse(path.exists())
        second = grid_strategy.ingest(store, GridExchange(), self.config, self.base,
                                      self.suggestion())
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(store.all("grid_suggestion")), 1)
        store.close()

    def test_status_and_clear(self):
        store = self.store(regime="choppy")
        grid_strategy.ingest(store, GridExchange(), self.config, self.base, self.suggestion())
        status = grid_strategy.status(store, self.base)
        self.assertTrue(status["overlay_fresh"])
        self.assertEqual(len(status["suggestions"]), 1)
        self.assertTrue(grid_strategy.clear(store)["cleared"])
        self.assertIsNone(store.get("grid_overlay", "latest"))
        store.close()


if __name__ == "__main__":
    unittest.main()
