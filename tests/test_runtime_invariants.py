import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from common import Store, digest, read_json, save_json, state_lock, utcnow
from risk_gate import evaluate
from executor import Engine
from analytics import summarize
from watchdog import run_once
from replay import replay
from strategy_registry import register, score, promote
from canary import tick as canary_tick
from supervisor import Heartbeat, Supervisor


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
            def fills(self, symbol, since=None):
                return [
                    {"clOrdId": "entry", "side": "sell", "fillSz": "2", "fillPx": "100", "fee": "-0.1"},
                    {"clOrdId": "exit", "side": "buy", "fillSz": "2", "fillPx": "90", "fee": "-0.1"},
                ]
            def bills(self, symbol, since=None):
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

    def test_missing_heartbeat_halts_after_consecutive_failures(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        with patch.dict(os.environ, {"TRADING_ENABLE_LIVE": "YES",
                                    "TRADING_WATCHDOG_FAILURE_THRESHOLD": "3"}):
            first = run_once(self.root)
            second = run_once(self.root)
            third = run_once(self.root)
        self.assertEqual(first["grace_remaining"], 2)
        self.assertFalse(first["halted"])
        self.assertEqual(second["grace_remaining"], 1)
        self.assertTrue(third["halted"])
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_watchdog_halt_does_not_wait_for_runtime_lock(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        config["mode"] = "demo"
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        with patch.dict(os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "1"}):
            with state_lock(self.root):
                result = run_once(self.root)
        self.assertTrue(result["halted"])
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_active_execution_gets_bounded_heartbeat_grace(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        config["mode"] = "demo"
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        old = datetime.fromtimestamp(time.time() - 90, timezone.utc).isoformat()
        save_json(self.root / "state" / "health.json", {"at": old, "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "proposal": {"symbol": "BTC-USDT-SWAP"},
        })
        store.close()

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return []

            def pending_orders(self):
                return []

            def algos(self):
                return []

        with patch("watchdog.OKX", Exchange):
            result = run_once(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["active"], "active")

    def test_active_execution_grace_remains_bounded(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        config["mode"] = "demo"
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        old = datetime.fromtimestamp(time.time() - 130, timezone.utc).isoformat()
        save_json(self.root / "state" / "health.json", {"at": old, "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "proposal": {"symbol": "BTC-USDT-SWAP"},
        })
        store.close()
        with patch.dict(os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "1"}):
            result = run_once(self.root)
        self.assertTrue(result["halted"])
        self.assertEqual(result["failures"], 1)

    def test_heartbeat_refresh_does_not_require_runtime_lock(self):
        heartbeat = Heartbeat(self.root, 15, state="running")
        with state_lock(self.root):
            heartbeat.start()
            health = read_json(self.root / "state" / "health.json")
            heartbeat.finish(state="idle")
        self.assertTrue(health["ok"])
        self.assertEqual(health["state"], "running")
        self.assertEqual(read_json(self.root / "state" / "health.json")["state"], "idle")

    def test_success_resets_reconciliation_failure_streak(self):
        config = json.loads(Path(__file__).parents[1].joinpath("state", "config.json").read_text())
        config["mode"] = "demo"
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        state = {"fail": True}

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                if state["fail"]:
                    raise ConnectionError("temporary transport failure")
                return []

            def pending_orders(self):
                return []

            def algos(self):
                return []

        with patch("watchdog.OKX", Exchange), patch.dict(
                os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "3"}):
            self.assertEqual(run_once(self.root)["failures"], 1)
            state["fail"] = False
            self.assertTrue(run_once(self.root)["ok"])
            state["fail"] = True
            self.assertEqual(run_once(self.root)["failures"], 1)
            self.assertFalse(run_once(self.root)["halted"])
            self.assertTrue(run_once(self.root)["halted"])

    def test_dynamic_symbol_refresh_skips_bad_tickers_individually(self):
        symbols = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
        config = {**self.config, "symbols": symbols, "max_notional_pct": .6,
                  "max_spread_pct": .001}

        def instrument(symbol):
            return {"instId": symbol, "state": "live", "ctType": "linear",
                    "settleCcy": "USDT", "ctValCcy": symbol.split("-")[0],
                    "ctVal": "0.01", "ctMult": "1", "minSz": "1"}

        class Exchange:
            def account(self):
                return {"equity": 1000}

            def instruments(self):
                return [instrument(symbol) for symbol in symbols]

            def tickers(self):
                now = str(int(time.time() * 1000))
                return [{"instId": "BTC-USDT-SWAP", "ts": now, "bidPx": "99.9",
                         "askPx": "100", "last": "100"},
                        {"instId": "ETH-USDT-SWAP", "ts": now, "bidPx": "bad",
                         "askPx": "100", "last": "100"},
                        {"instId": "UNLISTED-USDT-SWAP"}]

        supervisor = object.__new__(Supervisor)
        supervisor.exchange = Exchange()
        supervisor.config = config
        supervisor.candidate_symbols = tuple(symbols)
        self.assertEqual(supervisor.refresh_dynamic_symbols(), ["BTC-USDT-SWAP"])

    def test_submit_gate_rejection_does_not_trigger_cooldown(self):
        class MemoryStore:
            def __init__(self):
                self.records = []
                self.snapshots = {"b" * 32: {"price": 100.0}}

            def get(self, kind, key):
                if kind == "snapshot":
                    return self.snapshots.get(key)
                return None

            def all(self, kind):
                return list(self.records) if kind == "proposal" else []

            def put(self, kind, key, value, immutable=False):
                if kind == "proposal":
                    self.records.append(value)

        store = MemoryStore()
        supervisor = object.__new__(Supervisor)
        supervisor.store = store
        supervisor.config = {**self.config, "cooldown_seconds": 1800,
                             "strategy_version": "stable", "feature_version": "market-2"}
        supervisor.engine = type("EngineStub", (), {"active": lambda self: False})()
        rejected = dict(self.proposal)
        accepted = dict(self.proposal, proposal_id="c" * 32)
        with patch("supervisor.evaluate", side_effect=[
                {"ok": False, "errors": ["stale_snapshot"], "calculated_rr": 2.5},
                {"ok": True, "errors": [], "calculated_rr": 2.5},
        ]):
            first = supervisor.submit(rejected)
            second = supervisor.submit(accepted)
        self.assertEqual(first["state"], "rejected")
        self.assertEqual(second["state"], "pending")

    def test_technical_rejections_cannot_become_cooldown_sources(self):
        self.assertFalse(Supervisor._cooldown_source({
            "state": "rejected", "rejection": "symbol_direction_cooldown",
        }))
        self.assertFalse(Supervisor._cooldown_source({
            "state": "rejected", "rejection": "stale_snapshot",
        }))
        self.assertFalse(Supervisor._cooldown_source({
            "state": "rejected", "rejection": "review_timeout", "review_id": "c" * 32,
        }))
        self.assertTrue(Supervisor._cooldown_source({"state": "rejected", "verdict": {}}))

    def test_cooldown_rejection_does_not_extend_the_window(self):
        class MemoryStore:
            def __init__(self):
                self.records = []
                self.snapshot = {"price": 100.0}

            def get(self, kind, key):
                return self.snapshot if kind == "snapshot" else None

            def all(self, kind):
                return list(self.records) if kind == "proposal" else []

            def put(self, kind, key, value, immutable=False):
                if kind == "proposal":
                    self.records.append(value)

        supervisor = object.__new__(Supervisor)
        supervisor.store = MemoryStore()
        supervisor.config = {**self.config, "cooldown_seconds": 1800,
                             "strategy_version": "stable", "feature_version": "market-2"}
        supervisor.engine = type("EngineStub", (), {"active": lambda self: False})()
        gate = {"ok": True, "errors": [], "calculated_rr": 2.5}
        with patch("supervisor.evaluate", return_value=gate):
            with patch("supervisor.time.time", return_value=1000):
                first = supervisor.submit(dict(self.proposal))
            with patch("supervisor.time.time", return_value=1500):
                second = supervisor.submit(dict(self.proposal, proposal_id="c" * 32))
            with patch("supervisor.time.time", return_value=2801):
                third = supervisor.submit(dict(self.proposal, proposal_id="d" * 32))
        self.assertEqual(first["state"], "pending")
        self.assertEqual(second["rejection"], "symbol_direction_cooldown")
        self.assertEqual(third["state"], "pending")

    def test_strategy_registration_is_idempotent(self):
        store = Store(self.root)
        first = register(store, "baseline", "stable", "a" * 64, "market-2", "b" * 64, "active")
        second = register(store, "baseline", "stable", "a" * 64, "market-2", "b" * 64, "active")
        self.assertEqual(first["registered_at"], second["registered_at"])
        self.assertEqual(len(store.events("strategy_registered")), 1)
        with self.assertRaises(ValueError):
            register(store, "baseline", "stable", "c" * 64, "market-2", "b" * 64, "active")
        store.close()

    def test_replay_is_offline_and_idempotent(self):
        store = Store(self.root)
        base_features = {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 45.0, "rsi_4h": 60.0,
                         "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 101.0,
                         "low_24h": 90.0, "high_7d": 99.0, "low_7d": 90.0,
                         "closed_4h": 100.0, "closed_1h": 100.0, "volume_4h_ratio": 2.0,
                         "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}
        for index, price in enumerate((100.0, 110.0, 110.0)):
            store.put("snapshot", f"s{index}", {"snapshot_id": f"{index:032x}", "created_at": f"2026-09-05T00:0{index}:00+00:00",
                                                  "symbol": "BTC-USDT-SWAP", "price": price, "funding": 0.0,
                                                  "features": dict(base_features)}, immutable=True)
        first = replay(store, "challenger-test", "market-2", horizon=1)
        second = replay(store, "challenger-test", "market-2", horizon=1)
        self.assertGreater(len(first), 0)
        self.assertEqual(len(first), len(second))
        self.assertEqual(len(store.all("shadow_result")), len(first))
        self.assertTrue(any(item["exit_reason"] == "tp1" for item in first))
        store.close()

    def test_challenger_score_requires_sample_and_gate(self):
        store = Store(self.root)
        prompt_hash = "a" * 64
        policy_hash = "b" * 64
        register(store, "baseline", "challenger-1", prompt_hash, "market-2", policy_hash, "shadow")
        for index in range(3):
            store.put("shadow_result", f"r{index}", {"shadow_id": f"{index:032x}", "strategy_id": "baseline",
                                                    "strategy_version": "challenger-1", "strategy_hash": "c" * 64,
                                                    "symbol": "BTC-USDT-SWAP", "direction": "long", "net_pnl": 1.0})
        report = score(store, strategy_id="baseline", version="challenger-1", min_samples=3)
        self.assertTrue(report["eligible"])
        with self.assertRaises(ValueError):
            promote(store, "baseline", "challenger-1", "active", report, "operator")
        promoted = promote(store, "baseline", "challenger-1", "canary", report, "operator")
        self.assertEqual(promoted["status"], "canary")
        self.assertEqual(promote(store, "baseline", "challenger-1", "active", report, "operator")["status"], "active")
        store.close()

    def test_canary_uses_snapshots_without_exchange_orders(self):
        store = Store(self.root)
        register(store, "baseline", "canary-1", "a" * 64, "market-2", "b" * 64, "canary")
        features = {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 45.0, "rsi_4h": 60.0,
                    "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 101.0, "low_24h": 90.0,
                    "high_7d": 99.0, "low_7d": 90.0, "closed_4h": 100.0, "closed_1h": 100.0,
                    "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}
        for index, price in enumerate((100.0, 110.0)):
            store.put("snapshot", f"c{index}", {"snapshot_id": f"{index+10:032x}",
                                                  "created_at": f"2026-09-05T01:0{index}:00+00:00",
                                                  "symbol": "BTC-USDT-SWAP", "price": price,
                                                  "features": dict(features), "funding": 0.0}, immutable=True)
        result = canary_tick(store, {"canary_max_open_positions": 1, "taker_fee_pct": .0006})
        self.assertEqual(result["opened"], 1)
        self.assertEqual(result["closed"], 1)
        self.assertEqual(len(store.all("canary_result")), 1)
        self.assertEqual(store.all("canary_result")[0]["exit_reason"], "tp1")
        store.close()


if __name__ == "__main__":
    unittest.main()
