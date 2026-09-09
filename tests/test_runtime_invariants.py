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
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, digest, load_config, read_json, save_json, state_lock, utcnow
from support import base_config, clear_env, restore_env
from risk_gate import evaluate
from executor import Engine
from okx import ExchangeError
from analytics import summarize
from watchdog import run_once
from replay import _simulate, replay
from strategy_registry import (EVIDENCE_MODEL_VERSION, promote, register, score,
                               strategy_identity)
from canary import tick as canary_tick
from supervisor import (Heartbeat, Supervisor, register_active_strategy,
                       strategy_identity_status)


class RuntimeInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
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

    def test_live_mode_requires_explicit_deployment_environment(self):
        self.deploy_config()
        with patch.dict(os.environ, {"TRADING_MODE": "live", "TRADING_ENABLE_LIVE": "YES"}):
            self.assertEqual(load_config(self.root)["mode"], "live")

    def test_invalid_deployment_mode_is_rejected(self):
        self.deploy_config()
        with patch.dict(os.environ, {"TRADING_MODE": "paper"}):
            with self.assertRaisesRegex(ValueError, "TRADING_MODE must be demo or live"):
                load_config(self.root)

    def test_settlement_uses_registered_strategy_identity(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return [
                    {"clOrdId": "entry", "side": "buy", "fillSz": "1",
                     "fillPx": "100", "fee": "-0.1"},
                    {"clOrdId": "exit", "side": "sell", "fillSz": "1",
                     "fillPx": "110", "fee": "-0.1"},
                ]

            def bills(self, symbol, since=None):
                return []

        store = Store(self.root)
        strategy = register(store, "baseline", "stable", "a" * 64,
                            "market-2", "b" * 64, "active")
        proposal = {**self.proposal, "strategy_version": "stable"}
        execution = {"id": "c" * 32, "proposal_id": proposal["proposal_id"],
                     "proposal": proposal, "entry_id": "entry", "stop_id": "stop",
                     "orders": [{"client_id": "exit"}], "created_at": 1,
                     "entry_at": 1, "entry_price": 100, "account_equity": 100}
        config = {**self.config, "strategy_id": "baseline"}
        result = Engine(store, Exchange(), config)._settle(execution)
        self.assertEqual(result["strategy_hash"], strategy_identity(strategy))
        self.assertEqual(result["strategy_id"], "baseline")
        self.assertEqual(result["strategy_version"], "stable")
        store.close()

    def test_settlement_does_not_commit_entry_only_fills(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return [{"clOrdId": "entry", "side": "buy", "fillSz": "2",
                         "fillPx": "100", "fee": "-0.1"}]

            def bills(self, symbol, since=None):
                return []

        store = Store(self.root)
        engine = Engine(store, Exchange(), self.config)
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "entry_id": "entry", "stop_id": "stop",
                     "orders": [{"client_id": "exit"}], "created_at": 1,
                     "entry_at": 1, "entry_price": 100, "account_equity": 100}
        result = engine._settle(execution)
        self.assertEqual(result["settlement_status"], "pending_exit_fills")
        self.assertIsNone(store.get("trade_result", self.proposal["proposal_id"]))
        store.close()

    def test_pending_settlement_commits_complete_result_once(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return [
                    {"clOrdId": "entry", "side": "buy", "fillSz": "1",
                     "fillPx": "100", "fee": "-0.1"},
                    {"clOrdId": "exit", "side": "sell", "fillSz": "1",
                     "fillPx": "110", "fee": "-0.1"},
                ]

            def bills(self, symbol, since=None):
                return []

        store = Store(self.root)
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "state": "closed", "entry_id": "entry",
                     "stop_id": "stop", "orders": [{"client_id": "exit"}],
                     "created_at": 1, "entry_at": 1, "entry_price": 100,
                     "account_equity": 100}
        store.put("execution", execution["id"], execution)
        results = Engine(store, Exchange(), self.config).settle_pending()
        self.assertEqual(results[0]["settlement_status"], "complete")
        self.assertIsNotNone(store.get("trade_result", self.proposal["proposal_id"]))
        self.assertEqual(store.get("execution", execution["id"])["settlement"]["settlement_status"],
                         "complete")
        store.close()

    def test_settlement_rejects_exit_quantity_above_entry(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return [
                    {"clOrdId": "entry", "side": "buy", "fillSz": "1",
                     "fillPx": "100", "fee": "-0.1"},
                    {"clOrdId": "exit", "side": "sell", "fillSz": "2",
                     "fillPx": "110", "fee": "-0.1"},
                ]

            def bills(self, symbol, since=None):
                return []

        store = Store(self.root)
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "entry_id": "entry", "stop_id": "stop",
                     "orders": [{"client_id": "exit"}], "created_at": 1,
                     "entry_at": 1, "entry_price": 100, "account_equity": 100}
        result = Engine(store, Exchange(), self.config)._settle(execution)
        self.assertEqual(result["settlement_status"], "exit_quantity_mismatch")
        self.assertIsNone(store.get("trade_result", self.proposal["proposal_id"]))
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

    class FlatExchange:
        """Exchange stub with a clean, flat account."""

        def __init__(self, _config):
            pass

        def positions(self):
            return []

        def pending_orders(self):
            return []

        def algos(self, symbol=None):
            return []

    def deploy_config(self, **overrides):
        config = base_config(**overrides)
        config.update(overrides)
        (self.root / "state" / "config.json").write_text(json.dumps(config))
        return config

    def test_missing_heartbeat_with_active_position_halts_after_consecutive_failures(self):
        self.deploy_config()
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        with patch("watchdog.OKX", self.FlatExchange), patch.dict(
                os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "3"}):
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

    def test_flat_stale_heartbeat_does_not_halt(self):
        self.deploy_config()
        with patch("watchdog.OKX", self.FlatExchange), patch.dict(
                os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "1"}):
            result = run_once(self.root)
            second = run_once(self.root)
        self.assertFalse(result["halted"])
        self.assertTrue(result["flat"])
        self.assertEqual(second["failures"], 2)
        store = Store(self.root)
        self.assertIsNone(store.get("runtime", "halt"))
        store.close()

    def test_stale_heartbeat_auto_clears_when_flat_and_recovered(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("runtime", "halt", {"at": utcnow(), "reason": "stale or failed heartbeat"})
        store.close()
        with patch("watchdog.OKX", self.FlatExchange):
            result = run_once(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["auto_cleared"]["previous_reason"], "stale or failed heartbeat")
        store = Store(self.root)
        self.assertIsNone(store.get("runtime", "halt"))
        self.assertEqual(len(store.events("halt_auto_cleared")), 1)
        store.close()

    def test_auto_clear_leaves_non_heartbeat_halts_alone(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("runtime", "halt", {"at": utcnow(), "reason": "orphan exchange order or algo order"})
        store.close()
        with patch("watchdog.OKX", self.FlatExchange):
            result = run_once(self.root)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["auto_cleared"])
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_watchdog_halt_does_not_wait_for_runtime_lock(self):
        self.deploy_config()
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        with patch("watchdog.OKX", self.FlatExchange), patch.dict(
                os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "1"}):
            with state_lock(self.root):
                result = run_once(self.root)
        self.assertTrue(result["halted"])
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_active_execution_gets_bounded_heartbeat_grace(self):
        self.deploy_config()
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
        self.deploy_config()
        # Base age 180s, doubled to 360s while a position is exposed.
        old = datetime.fromtimestamp(time.time() - 400, timezone.utc).isoformat()
        save_json(self.root / "state" / "health.json", {"at": old, "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "proposal": {"symbol": "BTC-USDT-SWAP"},
        })
        store.close()
        with patch("watchdog.OKX", self.FlatExchange), patch.dict(
                os.environ, {"TRADING_WATCHDOG_FAILURE_THRESHOLD": "1"}):
            result = run_once(self.root)
        self.assertTrue(result["halted"])
        self.assertEqual(result["reason"], "stale or failed heartbeat")
        self.assertEqual(result["failures"], 1)

    def test_watchdog_closes_position_when_exchange_stop_is_missing(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "protected": True,
            "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        placed = []

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "2",
                         "mgnMode": "isolated", "posSide": "net"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                return []

            def place_order(self, body):
                placed.append(body)
                return {"ordId": "close"}

        with patch("watchdog.OKX", Exchange):
            result = run_once(self.root)
        self.assertEqual(result["reason"], "unprotected_position")
        self.assertEqual(result["action"], "closing")
        self.assertEqual(len(placed), 1)
        self.assertEqual(placed[0]["reduceOnly"], "true")
        self.assertEqual(placed[0]["side"], "sell")
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        self.assertIsNotNone(store.get("execution", "active")["pending_close"])
        store.close()

    def test_watchdog_checks_protection_even_with_stale_heartbeat(self):
        self.deploy_config()
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        placed = []

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "1",
                         "mgnMode": "isolated", "posSide": "net"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                return []

            def place_order(self, body):
                placed.append(body)
                return {"ordId": "close"}

        with patch("watchdog.OKX", Exchange):
            result = run_once(self.root)
        self.assertEqual(result["reason"], "unprotected_position")
        self.assertEqual(len(placed), 1)

    def test_watchdog_unknown_close_result_is_not_resubmitted(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        attempts = {"count": 0}

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "1",
                         "mgnMode": "isolated", "posSide": "net"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                return []

            def place_order(self, body):
                attempts["count"] += 1
                raise ExchangeError("unknown close result")

        with patch("watchdog.OKX", Exchange):
            first = run_once(self.root)
            second = run_once(self.root)
        self.assertEqual(first["reason"], "unprotected_close_failed")
        self.assertEqual(second["reason"], "unprotected_position")
        self.assertEqual(attempts["count"], 1)
        store = Store(self.root)
        self.assertIsNotNone(store.get("execution", "active")["pending_close"])
        store.close()

    def test_watchdog_accepts_verified_exchange_stop(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "2",
                         "mgnMode": "isolated", "posSide": "net"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                return [{"instId": "BTC-USDT-SWAP", "algoClOrdId": "stop",
                         "slTriggerPx": "90", "sz": "2", "side": "sell",
                         "reduceOnly": "true"}]

        with patch("watchdog.OKX", Exchange):
            result = run_once(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["active"], "active")

    def test_engine_places_stop_on_the_position_exit_side(self):
        class Exchange:
            def __init__(self):
                self.requests = []

            def algos(self, symbol=None):
                return []

            def place_stop(self, body):
                self.requests.append(body)
                return {"algoId": "native-stop"}

        store = Store(self.root)
        exchange = Exchange()
        engine = Engine(store, exchange, self.config)
        for direction, expected_side in (("long", "sell"), ("short", "buy")):
            execution = {"id": f"stop-{direction}",
                         "proposal_id": self.proposal["proposal_id"],
                         "proposal": {**self.proposal, "direction": direction},
                         "plan": {"stop_price": "90"},
                         "stop_id": f"stop-id-{direction}",
                         "orders": [], "state": "entered"}
            self.assertTrue(engine._stop(execution, 1))
            self.assertEqual(exchange.requests[-1]["side"], expected_side)
            self.assertEqual(exchange.requests[-1]["reduceOnly"], "true")
        store.close()

    def test_watchdog_rechecks_protection_after_acquiring_lock(self):
        self.deploy_config()
        save_json(self.root / "state" / "health.json", {"at": utcnow(), "ok": True})
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "demo", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        algo_calls = {"count": 0}
        placed = []

        class Exchange:
            def __init__(self, _config):
                pass

            def positions(self):
                return [{"instId": "BTC-USDT-SWAP", "pos": "2",
                         "mgnMode": "isolated", "posSide": "net"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                algo_calls["count"] += 1
                if algo_calls["count"] < 3:
                    return []
                return [{"instId": "BTC-USDT-SWAP", "algoClOrdId": "stop",
                         "slTriggerPx": "90", "sz": "2", "side": "sell",
                         "reduceOnly": "true"}]

            def place_order(self, body):
                placed.append(body)
                return {"ordId": "close"}

        with patch("watchdog.OKX", Exchange):
            result = run_once(self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["protection"], "protected")
        self.assertEqual(placed, [])
        store = Store(self.root)
        self.assertIsNone(store.get("runtime", "halt"))
        store.close()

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
        self.deploy_config()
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

    def test_submit_rejects_mismatched_strategy_identity(self):
        class MemoryStore:
            def get(self, kind, key):
                return None

            def all(self, kind):
                return []

        supervisor = object.__new__(Supervisor)
        supervisor.store = MemoryStore()
        supervisor.config = {**self.config, "strategy_version": "stable",
                             "feature_version": "market-2"}
        proposal = {**self.proposal, "strategy_version": "other"}
        with self.assertRaisesRegex(ValueError, "active policy"):
            supervisor.submit(proposal)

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
        register(store, "challenger-test", "market-2", "a" * 64,
                 "market-2", digest(self.config), "shadow")
        base_features = {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 45.0, "rsi_4h": 60.0,
                         "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 101.0,
                         "low_24h": 90.0, "high_7d": 99.0, "low_7d": 90.0,
                         "closed_4h": 100.0, "closed_1h": 100.0, "volume_4h_ratio": 2.0,
                         "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}
        for index, price in enumerate((100.0, 110.0, 110.0)):
            store.put("snapshot", f"s{index}", {"snapshot_id": f"{index:032x}", "created_at": f"2026-09-05T00:0{index}:00+00:00",
                                                  "symbol": "BTC-USDT-SWAP", "price": price, "funding": 0.0,
                                                  "features": dict(base_features)}, immutable=True)
        first = replay(store, "challenger-test", "market-2", horizon=1,
                       config=self.config)
        second = replay(store, "challenger-test", "market-2", horizon=1,
                        config=self.config)
        self.assertGreater(len(first), 0)
        self.assertEqual(len(first), len(second))
        self.assertEqual(len(store.all("shadow_result")), len(first))
        self.assertTrue(any(any(leg["reason"] == "tp1" for leg in item["exit_legs"])
                            for item in first))
        store.close()

    def test_replay_requires_registered_strategy(self):
        store = Store(self.root)
        with self.assertRaisesRegex(ValueError, "not registered"):
            replay(store, "missing", "v1", horizon=1, config=self.config)
        store.close()

    def test_replay_uses_post_entry_candle_extremes_conservatively(self):
        candidate = {"direction": "long", "entry": 100.0, "stop": 90.0,
                     "tp1": 110.0, "tp2": 120.0,
                     "created_at": "2026-09-05T00:00:00+00:00"}
        future = [{"created_at": "2026-09-05T02:00:00+00:00", "price": 105.0,
                   "candles_1h": [[str(1788566400000), "100", "111", "89", "105",
                                    "1", "0", "0", "1"]]}]
        result = _simulate(candidate, future, self.config)
        self.assertEqual(result["exit_reason"], "stop_loss")
        self.assertEqual(result["exit_price"], 90.0)

    def test_replay_applies_time_reduce_then_time_close(self):
        candidate = {"direction": "long", "entry": 100.0, "stop": 50.0,
                     "tp1": 200.0, "tp2": 300.0,
                     "created_at": "2026-09-05T00:00:00+00:00"}
        future = [
            {"created_at": "2026-09-06T01:00:00+00:00", "price": 110.0},
            {"created_at": "2026-09-07T01:00:00+00:00", "price": 111.0},
        ]
        result = _simulate(candidate, future, self.config)
        self.assertEqual([leg["reason"] for leg in result["exit_legs"]],
                         ["time_reduce", "time_close"])
        self.assertEqual([leg["quantity"] for leg in result["exit_legs"]], [.5, .5])

    def test_replay_records_tp1_before_tp2_in_same_observation(self):
        candidate = {"direction": "long", "entry": 100.0, "stop": 90.0,
                     "tp1": 110.0, "tp2": 120.0,
                     "created_at": "2026-09-05T00:00:00+00:00"}
        result = _simulate(candidate, [
            {"created_at": "2026-09-05T01:00:00+00:00", "price": 121.0},
        ], self.config)
        self.assertEqual([leg["reason"] for leg in result["exit_legs"]], ["tp1", "tp2"])
        self.assertEqual([leg["quantity"] for leg in result["exit_legs"]], [.5, .5])

    def test_challenger_score_requires_sample_and_gate(self):
        store = Store(self.root)
        prompt_hash = "a" * 64
        policy_hash = "b" * 64
        strategy = register(store, "baseline", "challenger-1", prompt_hash,
                            "market-2", policy_hash, "shadow")
        identity = strategy_identity(strategy)
        for index in range(3):
            store.put("shadow_result", f"r{index}", {"shadow_id": f"{index:032x}", "strategy_id": "baseline",
                                                    "strategy_version": "challenger-1", "strategy_hash": identity,
                                                    "simulation_version": EVIDENCE_MODEL_VERSION,
                                                    "symbol": "BTC-USDT-SWAP", "direction": "long", "net_pnl": 1.0})
        report = score(store, strategy_id="baseline", version="challenger-1", min_samples=3)
        self.assertTrue(report["eligible"])
        with self.assertRaises(ValueError):
            promote(store, "baseline", "challenger-1", "active", report, "operator")
        promoted = promote(store, "baseline", "challenger-1", "canary", report, "operator")
        self.assertEqual(promoted["status"], "canary")
        self.assertEqual(promote(store, "baseline", "challenger-1", "active", report, "operator")["status"], "active")
        store.close()

    def test_promotion_rejects_modified_score_report(self):
        store = Store(self.root)
        strategy = register(store, "baseline", "challenger-1", "a" * 64,
                            "market-2", "b" * 64, "shadow")
        identity = strategy_identity(strategy)
        store.put("shadow_result", "r1", {
            "shadow_id": "1" * 32, "strategy_id": "baseline",
            "strategy_version": "challenger-1", "strategy_hash": identity,
            "simulation_version": EVIDENCE_MODEL_VERSION,
            "symbol": "BTC-USDT-SWAP", "direction": "long", "net_pnl": 1.0,
        })
        report = score(store, strategy_id="baseline", version="challenger-1",
                       min_samples=1)
        forged = {**report, "stats": {**report["stats"], "net_pnl": 999}}
        with self.assertRaisesRegex(ValueError, "immutable locally generated"):
            promote(store, "baseline", "challenger-1", "canary", forged, "operator")
        store.close()

    def test_promotion_rejects_score_after_evidence_changes(self):
        store = Store(self.root)
        strategy = register(store, "baseline", "challenger-1", "a" * 64,
                            "market-2", "b" * 64, "shadow")
        identity = strategy_identity(strategy)
        first = {"shadow_id": "1" * 32, "strategy_id": "baseline",
                 "strategy_version": "challenger-1", "strategy_hash": identity,
                 "simulation_version": EVIDENCE_MODEL_VERSION,
                 "symbol": "BTC-USDT-SWAP", "direction": "long", "net_pnl": 1.0}
        store.put("shadow_result", first["shadow_id"], first)
        report = score(store, strategy_id="baseline", version="challenger-1", min_samples=1)
        second = {**first, "shadow_id": "2" * 32, "net_pnl": -2.0}
        store.put("shadow_result", second["shadow_id"], second)
        with self.assertRaisesRegex(ValueError, "stale"):
            promote(store, "baseline", "challenger-1", "canary", report, "operator")
        store.close()

    def test_challenger_score_quarantines_mismatched_strategy_hash(self):
        store = Store(self.root)
        register(store, "baseline", "challenger-1", "a" * 64,
                 "market-2", "b" * 64, "shadow")
        store.put("shadow_result", "r1", {
            "shadow_id": "1" * 32, "strategy_id": "baseline",
            "strategy_version": "challenger-1", "strategy_hash": "c" * 64,
            "symbol": "BTC-USDT-SWAP", "direction": "long", "net_pnl": 1.0,
        })
        report = score(store, strategy_id="baseline", version="challenger-1", min_samples=1)
        self.assertEqual(report["rejected_results"], 1)
        self.assertEqual(report["stats"]["trades"], 0)
        self.assertFalse(report["eligible"])
        store.close()

    def test_canary_uses_snapshots_without_exchange_orders(self):
        store = Store(self.root)
        canary_config = {**self.config, "canary_max_open_positions": 1,
                         "feature_version": "market-2"}
        register(store, "baseline", "canary-1", "a" * 64, "market-2",
                 digest(canary_config), "canary")
        features = {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 45.0, "rsi_4h": 60.0,
                    "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 101.0, "low_24h": 90.0,
                    "high_7d": 99.0, "low_7d": 90.0, "closed_4h": 100.0, "closed_1h": 100.0,
                    "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}
        for index, price in enumerate((100.0, 110.0, 111.0)):
            store.put("snapshot", f"c{index}", {"snapshot_id": f"{index+10:032x}",
                                                  "created_at": f"2026-09-05T01:0{index}:00+00:00",
                                                  "symbol": "BTC-USDT-SWAP", "price": price,
                                                  "features": dict(features), "funding": 0.0}, immutable=True)
        result = canary_tick(store, canary_config)
        self.assertEqual(result["opened"], 1)
        self.assertEqual(result["closed"], 1)
        self.assertEqual(len(store.all("canary_result")), 1)
        canary_result = store.all("canary_result")[0]
        self.assertEqual(canary_result["exit_reason"], "tp2")
        self.assertEqual([leg["reason"] for leg in canary_result["exit_legs"]],
                         ["tp1", "tp2"])
        store.close()

    def test_canary_closes_remaining_position_after_48_hours(self):
        store = Store(self.root)
        canary_config = {**self.config, "canary_max_open_positions": 1,
                         "feature_version": "market-2", "close_at_hours": 48}
        register(store, "baseline", "canary-1", "a" * 64, "market-2",
                 digest(canary_config), "canary")
        features = {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 45.0, "rsi_4h": 60.0,
                    "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 101.0, "low_24h": 90.0,
                    "high_7d": 99.0, "low_7d": 90.0, "closed_4h": 100.0, "closed_1h": 100.0,
                    "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}
        points = (
            ("2026-09-05T01:00:00+00:00", 100.0),
            ("2026-09-05T02:00:00+00:00", 108.0),
            ("2026-09-07T02:00:00+00:00", 106.0),
        )
        for index, (created_at, price) in enumerate(points):
            store.put("snapshot", f"t{index}", {"snapshot_id": f"{index+20:032x}",
                                                  "created_at": created_at,
                                                  "symbol": "BTC-USDT-SWAP", "price": price,
                                                  "features": dict(features), "funding": 0.0}, immutable=True)
        result = canary_tick(store, canary_config)
        self.assertEqual(result["opened"], 1)
        self.assertEqual(result["closed"], 1)
        canary_result = store.all("canary_result")[0]
        self.assertEqual(canary_result["exit_reason"], "time_close")
        self.assertEqual([leg["reason"] for leg in canary_result["exit_legs"]],
                         ["tp1", "time_close"])
        self.assertAlmostEqual(sum(leg["quantity"] for leg in canary_result["exit_legs"]), 1.0)
        store.close()

    def test_settlement_matches_exchange_native_close_without_client_id(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return [
                    {"clOrdId": "entry", "ordId": "e1", "side": "buy", "fillSz": "1",
                     "fillPx": "100", "fee": "-0.1", "ts": "2000"},
                    {"clOrdId": "algo-trigger-9", "ordId": "x1", "side": "sell",
                     "fillSz": "1", "fillPx": "110", "fee": "-0.1", "ts": "3000"},
                ]

            def bills(self, symbol, since=None):
                return []

        store = Store(self.root)
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "entry_id": "entry",
                     "entry_order": {"ordId": "e1"}, "stop_id": "stop", "orders": [],
                     "created_at": 1, "entry_at": 1, "entry_price": 100,
                     "account_equity": 100}
        result = Engine(store, Exchange(), self.config)._settle(execution)
        self.assertEqual(result["settlement_status"], "complete")
        self.assertEqual(result["fill_match"], "symbol_window")
        self.assertAlmostEqual(result["gross_pnl"], 10.0)
        self.assertIsNotNone(store.get("trade_result", self.proposal["proposal_id"]))
        store.close()

    def test_settlement_gap_alerts_and_estimates_from_equity_delta(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return []

            def bills(self, symbol, since=None):
                return []

            def positions(self):
                return []

            def account(self):
                return {"equity": 97.41}

        store = Store(self.root)
        closed_at = time.time() - 7200
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "state": "closed", "entry_id": "entry",
                     "stop_id": "stop", "orders": [], "created_at": closed_at,
                     "closed_at": closed_at, "entry_at": closed_at, "entry_price": 100,
                     "account_equity": 100.0, "exit_reason": "exchange_flat"}
        store.put("execution", execution["id"], execution)
        engine = Engine(store, Exchange(), {**self.config, "settlement_gap_seconds": 3600})
        results = engine.settle_pending()
        self.assertEqual(results[0]["settlement_status"], "estimated_equity_delta")
        self.assertTrue(results[0]["estimated"])
        self.assertAlmostEqual(results[0]["net_pnl"], -2.59)
        ledger = store.get("trade_result", self.proposal["proposal_id"])
        self.assertTrue(ledger["estimated"])
        self.assertEqual(ledger["exit_reason"], "exchange_flat")
        self.assertEqual(len(store.events("settlement_gap")), 1)
        self.assertEqual(len(store.events("settlement_estimated")), 1)
        store.close()

    def test_settlement_gap_refuses_estimate_when_a_later_execution_exists(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return []

            def bills(self, symbol, since=None):
                return []

            def positions(self):
                return []

            def account(self):
                raise AssertionError("a later trade owns the equity delta")

        store = Store(self.root)
        closed_at = time.time() - 7200
        older = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                 "proposal": self.proposal, "state": "closed", "entry_id": "entry",
                 "stop_id": "stop", "orders": [], "created_at": closed_at,
                 "closed_at": closed_at, "entry_at": closed_at, "entry_price": 100,
                 "account_equity": 100.0, "exit_reason": "exchange_flat"}
        # The later trade is still inside its own grace period, so only the older
        # execution reaches the gap check and must refuse the estimate.
        recent = time.time() - 60
        later = {**older, "id": "d" * 32, "proposal_id": "e" * 32,
                 "created_at": recent, "closed_at": recent, "entry_at": recent}
        store.put("execution", older["id"], older)
        store.put("execution", later["id"], later)
        engine = Engine(store, Exchange(), {**self.config, "settlement_gap_seconds": 3600})
        results = engine.settle_pending()
        self.assertEqual([item["settlement_status"] for item in results],
                         ["pending_exchange_fills", "pending_exchange_fills"])
        self.assertIsNone(store.get("trade_result", self.proposal["proposal_id"]))
        self.assertEqual(len(store.events("settlement_gap")), 1)
        unresolved = store.events("settlement_gap_unresolved")
        self.assertEqual(len(unresolved), 1)
        self.assertIn("later execution", unresolved[0]["payload"]["reason"])
        store.close()

    def test_settlement_retries_even_when_reconciliation_halts(self):
        class Exchange:
            def positions(self):
                return [{"instId": "ETH-USDT-SWAP", "pos": "1"}]

            def pending_orders(self):
                return []

            def algos(self, symbol=None):
                return []

            def fills(self, symbol, since=None):
                return []

            def bills(self, symbol, since=None):
                return []

            def account(self):
                raise AssertionError("estimation must not run while a position is open")

        store = Store(self.root)
        closed_at = time.time() - 7200
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "state": "closed", "entry_id": "entry",
                     "stop_id": "stop", "orders": [], "created_at": closed_at,
                     "closed_at": closed_at, "entry_at": closed_at, "entry_price": 100,
                     "account_equity": 100.0, "exit_reason": "exchange_flat"}
        store.put("execution", execution["id"], execution)
        engine = Engine(store, Exchange(), {**self.config, "settlement_gap_seconds": 3600})
        result = engine.tick()
        self.assertEqual(result["state"], "halted")
        self.assertEqual(len(store.events("settlement_gap")), 1)
        self.assertEqual(len(store.events("settlement_gap_unresolved")), 1)
        self.assertIsNone(store.get("trade_result", self.proposal["proposal_id"]))
        store.close()

    def test_settlement_gap_stays_pending_inside_the_grace_period(self):
        class Exchange:
            def fills(self, symbol, since=None):
                return []

            def bills(self, symbol, since=None):
                return []

            def account(self):
                raise AssertionError("estimation must not run inside the grace period")

        store = Store(self.root)
        execution = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                     "proposal": self.proposal, "state": "closed", "entry_id": "entry",
                     "stop_id": "stop", "orders": [], "created_at": time.time() - 60,
                     "closed_at": time.time() - 60, "entry_at": time.time() - 60,
                     "entry_price": 100, "account_equity": 100.0}
        store.put("execution", execution["id"], execution)
        engine = Engine(store, Exchange(), {**self.config, "settlement_gap_seconds": 3600})
        results = engine.settle_pending()
        self.assertEqual(results[0]["settlement_status"], "pending_exchange_fills")
        self.assertIsNone(store.get("trade_result", self.proposal["proposal_id"]))
        self.assertEqual(store.events("settlement_gap"), [])
        store.close()

    def test_analytics_separates_estimated_results(self):
        store = Store(self.root)
        store.put("trade_result", "r1", {"symbol": "BTC-USDT-SWAP", "direction": "long",
                                         "strategy_hash": "h", "net_pnl": 2, "estimated": False})
        store.put("trade_result", "r2", {"symbol": "BTC-USDT-SWAP", "direction": "long",
                                         "strategy_hash": "h", "net_pnl": -1, "estimated": True,
                                         "settlement_status": "estimated_equity_delta"})
        report = summarize(store)
        self.assertEqual(report["trades"], 2)
        self.assertEqual(report["estimated_trades"], 1)
        self.assertEqual(report["fill_backed_trades"], 1)
        self.assertEqual(report["groups"][0]["estimated_trades"], 1)
        self.assertEqual(report["groups"][0]["fill_backed_trades"], 1)
        store.close()

    def test_ingest_archives_processed_mailbox_files(self):
        class IngestSupervisor(Supervisor):
            def __init__(self, store):
                self.store = store

            def submit(self, value):
                return {"state": "pending"}

            def verdict(self, value):
                return {"state": "approved"}

        store = Store(self.root)
        (self.root / "proposals").mkdir(exist_ok=True)
        (self.root / "verdicts").mkdir(exist_ok=True)
        (self.root / "proposals" / "p1.json").write_text("{}")
        (self.root / "verdicts" / "v1.json").write_text("{}")
        archived = IngestSupervisor(store).ingest()
        self.assertEqual(sorted(archived), ["archive/inbox/%s/proposals/p1.json" % utcnow()[:10].replace("-", ""),
                                            "archive/inbox/%s/verdicts/v1.json" % utcnow()[:10].replace("-", "")])
        self.assertFalse((self.root / "proposals" / "p1.json").exists())
        self.assertTrue((self.root / "archive" / "inbox" / utcnow()[:10].replace("-", "")
                         / "proposals" / "p1.json").exists())
        self.assertIsNotNone(store.get("inbox", "proposals/p1.json"))
        store.close()




    def test_deploy_config_ignores_workspace_overrides(self):
        # A deployment checkout may carry an uncommitted mode:live override in
        # state/config.json; tests must not inherit it (issue #20).
        polluted = self.root / "polluted.json"
        polluted.write_text(json.dumps({**base_config(), "mode": "live"}))
        with patch("support.CONFIG_FIXTURE", polluted):
            config = self.deploy_config()
        self.assertEqual(config["mode"], "demo")

    def test_watchdog_result_shape_is_stable_on_every_path(self):
        self.deploy_config()
        store = Store(self.root)
        store.put("execution", "active", {
            "id": "active", "state": "active", "mode": "live", "entry_id": "entry",
            "stop_id": "stop", "orders": [], "plan": {"stop_price": "90"},
            "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "long"},
        })
        store.close()
        with patch("watchdog.OKX", self.FlatExchange):
            value = run_once(self.root)
        self.assertEqual(value["reason"], "mode_mismatch")
        for key in ("ok", "reason", "halted", "failures", "threshold", "grace_remaining",
                    "active", "halt", "auto_cleared", "flat", "protection", "action",
                    "heartbeat_age", "error"):
            self.assertIn(key, value)
        store = Store(self.root)
        self.assertIsNotNone(store.get("runtime", "halt"))
        store.close()

    def test_preflight_reports_strategy_identity_drift(self):
        store = Store(self.root)
        config = {**self.config, "strategy_id": "baseline", "strategy_version": "v1",
                  "feature_version": "market-2"}
        register(store, "baseline", "v1", "a" * 64, "market-2", digest(config), "active")
        status = strategy_identity_status(store, config)
        self.assertFalse(status["ok"])
        self.assertEqual(status["drift"]["changed"], ["prompt_hash"])
        self.assertIn("strategy_version", status["remedy"])
        store.close()

    def test_preflight_is_clean_for_a_matching_identity(self):
        store = Store(self.root)
        config = {**self.config, "strategy_id": "baseline", "strategy_version": "v1",
                  "feature_version": "market-2"}
        register_active_strategy(store, config)
        status = strategy_identity_status(store, config)
        self.assertTrue(status["ok"])
        self.assertTrue(status["registered"])
        self.assertIsNone(status["drift"])
        store.close()

    def test_register_active_strategy_alerts_and_fails_on_drift(self):
        store = Store(self.root)
        config = {**self.config, "strategy_id": "baseline", "strategy_version": "v1",
                  "feature_version": "market-2"}
        register(store, "baseline", "v1", "a" * 64, "market-2", digest(config), "active")
        with self.assertRaisesRegex(ValueError, "strategy_version"):
            register_active_strategy(store, config)
        codes = [item["payload"]["code"] for item in store.events("alert")]
        self.assertIn("strategy_identity_drift", codes)
        store.close()

if __name__ == "__main__":
    unittest.main()
