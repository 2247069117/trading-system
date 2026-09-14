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
from common import Store, utcnow
from support import clear_env, restore_env
from grid import (DEFAULT_POLICY, build_request, decide, doctor, open_grid, plan,
                  policy, snapshot_state, stop_grid, sync, validate)
from okx import UnknownResult
from regime import DEFAULT_POLICY as REGIME_POLICY


class NoCallExchange:
    """Fails the test if any exchange method is reached."""

    def __getattr__(self, name):
        def boom(*args, **kwargs):
            raise AssertionError("exchange must not be called: " + name)
        return boom


class GridExchange:
    def __init__(self, price=60000.0, equity=131.0, available=131.0, grids=None,
                 create_error=None, history=None):
        self.price = price
        self.equity = equity
        self.available = available
        self.grids = list(grids or [])
        self.create_error = create_error
        self.history = history
        self.created = []
        self.stopped = []

    def instruments(self, inst_type="SWAP"):
        return [{"instId": "BTC-USDT", "state": "live", "tickSz": "0.1", "lotSz": "0.00000001",
                 "minSz": "0.00001"}]

    def ticker(self, symbol):
        return {"instId": symbol, "ts": str(int(time.time() * 1000)),
                "bidPx": str(self.price - 0.5), "askPx": str(self.price + 0.5),
                "last": str(self.price)}

    def account(self):
        return {"equity": self.equity, "available": self.available}

    def grid_pending(self, algo_ord_type, inst_id=None):
        return list(self.grids)

    def grid_create(self, body):
        if self.create_error:
            raise self.create_error
        self.created.append(body)
        return {"algoId": "algo-1", "algoClOrdId": body["algoClOrdId"]}

    def grid_stop(self, body):
        self.stopped.append(body)
        return {"algoId": body["algoId"]}

    def grid_history(self, algo_ord_type, algo_id):
        return self.history


class ListEnvelopeExchange(GridExchange):
    """grid_create as the live endpoint answers: the raw one-element data list.

    The stub above returns the unwrapped row, which is what `okx.grid_create` now
    hands back — but the write path itself must survive either shape.
    """

    def grid_create(self, body):  # type: ignore[override]  # deliberately the raw envelope
        return [super().grid_create(body)]


def regime_record(label, age=0.0):
    created = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
    return {"schema_version": 1, "created_at": created, "state": "assessed", "label": label,
            "risk_multiplier": 0.75, "disabled_conditions": [], "metrics": {}, "errors": [],
            "policy": {**REGIME_POLICY, "ttl_seconds": 3600}}


class GridPilotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        self.config = {"mode": "demo", "max_spread_pct": 0.001}
        self.policy = validate({**DEFAULT_POLICY, "enabled": True,
                                "open_regimes": ["choppy"],
                                "close_regimes": ["trending", "high_volatility"]})
        self.counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def store(self, regime="choppy", age=0.0, executions=(), halt=None):
        self.counter += 1
        root = self.root / ("store%d" % self.counter)
        root.mkdir()
        store = Store(root)
        store.put("regime", "latest", regime_record(regime, age))
        for index, state in enumerate(executions):
            store.put("execution", "e%d" % index,
                      {"id": "e%d" % index, "state": state,
                       "proposal": {"symbol": "BTC-USDT-SWAP"}})
        if halt:
            store.put("runtime", "halt", {"at": utcnow(), "reason": halt})
        return store

    def test_shipped_default_policy_is_disabled(self):
        # The shipped default is off; the tracked file may be locally enabled for
        # the pilot, so only its structure is asserted here (issue #20 lesson).
        self.assertFalse(DEFAULT_POLICY["enabled"])
        value = policy(Path(__file__).parents[1])
        self.assertIn(value["algo_ord_type"], ("grid", "contract_grid"))
        self.assertLessEqual(value["pilot_capital_usdt"], value["max_capital_usdt"])
        self.assertLessEqual(value["pilot_capital_usdt"], 100.0)

    def test_disabled_pilot_never_plans_an_order(self):
        store = self.store()
        result = plan(store, NoCallExchange(), self.config, {**self.policy, "enabled": False})
        self.assertEqual(result["action"], "disabled")
        self.assertNotIn("request", result)
        store.close()

    def test_open_requires_confirm_and_the_environment_gate(self):
        store = self.store()
        exchange = GridExchange()
        prepared = plan(store, exchange, self.config, self.policy)
        self.assertEqual(prepared["action"], "open")
        refused = open_grid(store, exchange, self.config, self.policy, confirm=False)
        self.assertEqual(refused["action"], "refused")
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "NO"}):
            refused = open_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertEqual(refused["action"], "refused")
        self.assertIn("TRADING_GRID_ENABLE_LIVE", refused["reason"])
        self.assertEqual(exchange.created, [])
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            opened = open_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertEqual(opened["action"], "opened")
        self.assertEqual(len(exchange.created), 1)
        body = exchange.created[0]
        self.assertEqual(body["instId"], "BTC-USDT")
        self.assertEqual(body["algoOrdType"], "grid")
        self.assertEqual(body["gridNum"], "20")
        self.assertEqual(body["runType"], "1")
        self.assertEqual(body["quoteSz"], "25.0")
        self.assertLess(float(body["slTriggerPx"]), float(body["minPx"]))
        self.assertLess(float(body["minPx"]), 60000.0)
        self.assertGreater(float(body["maxPx"]), 60000.0)
        self.assertEqual(store.get("grid", body["algoClOrdId"])["state"], "running")
        store.close()

    def test_a_list_shaped_create_response_still_converges_the_record(self):
        """2026-09-14: the live envelope crashed the open after the grid was already live.

        The write succeeded on the exchange, the local record stayed `requested`, and
        only a `sync` linked the algo id afterwards.
        """
        store = self.store()
        exchange = ListEnvelopeExchange()
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            opened = open_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertEqual(opened["action"], "opened")
        body = exchange.created[0]
        record = store.get("grid", body["algoClOrdId"])
        self.assertEqual(record["state"], "running")
        self.assertEqual(record["algo_id"], "algo-1")
        store.close()

    def test_open_holds_outside_the_flat_regime(self):
        store = self.store(regime="trending")
        exchange = GridExchange()
        result = plan(store, exchange, self.config, self.policy)
        self.assertEqual(result["action"], "hold")
        self.assertIn("not an open regime", result["reason"])
        store.close()

    def test_stale_regime_never_opens(self):
        store = self.store(regime="choppy", age=7200)
        result = plan(store, NoCallExchange(), self.config, self.policy)
        self.assertEqual(result["action"], "hold")
        self.assertIn("stale", result["reason"])
        store.close()

    def test_open_holds_while_v2_is_exposed_or_halted(self):
        store = self.store(executions=("active",))
        self.assertEqual(plan(store, GridExchange(), self.config, self.policy)["action"], "hold")
        store.close()
        store = self.store(halt="stale or failed heartbeat")
        result = plan(store, GridExchange(), self.config, self.policy)
        self.assertEqual(result["action"], "hold")
        self.assertIn("circuit breaker", result["reason"])
        store.close()

    def test_running_grid_is_stopped_when_the_regime_turns(self):
        grids = [{"algoId": "algo-1", "algoClOrdId": "client-1", "instId": "BTC-USDT",
                  "state": "running"}]
        store = self.store(regime="trending")
        exchange = GridExchange(grids=grids)
        self.assertEqual(plan(store, exchange, self.config, self.policy)["action"], "stop")
        refused = stop_grid(store, exchange, self.config, self.policy, confirm=False)
        self.assertEqual(refused["action"], "refused")
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            stopped = stop_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertEqual(stopped["action"], "stopped")
        self.assertEqual(exchange.stopped[0]["algoId"], "algo-1")
        self.assertEqual(exchange.stopped[0]["stopType"], "1")
        self.assertEqual(exchange.stopped[0]["algoOrdType"], "grid")
        store.close()

    def test_running_grid_is_kept_while_the_regime_stays_flat(self):
        grids = [{"algoId": "algo-1", "algoClOrdId": "client-1", "instId": "BTC-USDT"}]
        store = self.store(regime="choppy")
        exchange = GridExchange(grids=grids)
        result = plan(store, exchange, self.config, self.policy)
        self.assertEqual(result["action"], "hold")
        self.assertIn("already pending", result["reason"])
        store.close()

    def test_unknown_write_result_is_recorded_and_not_retried(self):
        store = self.store()
        exchange = GridExchange(create_error=UnknownResult("transport failure"))
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            result = open_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertEqual(result["action"], "unknown")
        record = store.get("grid", result["record"]["id"])
        self.assertEqual(record["state"], "unknown")
        self.assertEqual(len(store.events("grid_unknown")), 1)
        self.assertEqual(exchange.created, [])
        self.assertIsNone(store.get("runtime", "halt"))
        store.close()

    def test_known_rejection_does_not_halt_v2(self):
        store = self.store()
        exchange = GridExchange(create_error=Exception("OKX item 51000: bad params"))
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            with self.assertRaises(Exception):
                open_grid(store, exchange, self.config, self.policy, confirm=True)
        self.assertIsNone(store.get("runtime", "halt"))
        store.close()

    def test_pilot_capital_above_the_cap_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "exceeds grid.max_capital_usdt"):
            validate({**DEFAULT_POLICY, "pilot_capital_usdt": 40.0, "max_capital_usdt": 30.0})
        with self.assertRaisesRegex(ValueError, "within"):
            validate({**DEFAULT_POLICY, "pilot_capital_usdt": 500.0, "max_capital_usdt": 500.0})

    def test_overlapping_regime_lists_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "disjoint"):
            validate({**DEFAULT_POLICY, "open_regimes": ["choppy"],
                      "close_regimes": ["choppy"]})

    def test_build_request_rejects_spacing_below_tick(self):
        instrument = {"instId": "BTC-USDT", "tickSz": "0.1"}
        with self.assertRaisesRegex(ValueError, "spacing"):
            build_request({**self.policy, "lower_pct": 0.0000001, "upper_pct": 0.0000001},
                          60000.0, instrument, "c" * 32)

    def test_contract_grid_uses_margin_and_leverage(self):
        instrument = {"instId": "BTC-USDT-SWAP", "tickSz": "0.1"}
        request = build_request({**self.policy, "algo_ord_type": "contract_grid",
                                 "symbol": "BTC-USDT-SWAP"}, 60000.0, instrument, "c" * 32)
        body = request["body"]
        self.assertEqual(body["sz"], "25.0")
        self.assertEqual(body["lever"], "3")
        self.assertEqual(body["direction"], "neutral")
        self.assertEqual(body["basePos"], "false")
        self.assertNotIn("quoteSz", body)

    def test_sync_links_local_records_without_ordering(self):
        grids = [{"algoId": "algo-9", "algoClOrdId": "client-9", "instId": "BTC-USDT"}]
        store = self.store()
        store.put("grid", "client-9", {"id": "client-9", "state": "submitted"})
        exchange = GridExchange(grids=grids)
        result = sync(store, exchange, self.policy)
        self.assertEqual(result["pending"], 1)
        self.assertEqual(result["linked"][0]["algo_id"], "algo-9")
        self.assertEqual(store.get("grid", "client-9")["state"], "running")
        self.assertEqual(exchange.created, [])
        store.close()

    def test_sync_closes_a_local_record_the_exchange_no_longer_has(self):
        """A finished pilot must not stay `running` locally: stale live records
        made every consumer (monitor, future capacity checks) misread it."""
        store = self.store()
        store.put("grid", "client-1", {"id": "client-1", "state": "running",
                                       "symbol": self.policy["symbol"], "algo_id": "algo-1"})
        exchange = GridExchange(grids=[], history={"state": "stopped", "gridProfit": "0.5",
                                                 "floatProfit": "-0.8", "pnlRatio": "-0.01"})
        result = sync(store, exchange, self.policy)
        self.assertEqual(result["pending"], 0)
        self.assertEqual([item["id"] for item in result["closed"]], ["client-1"])
        record = store.get("grid", "client-1")
        self.assertEqual(record["state"], "closed")
        self.assertEqual(record["close_reason"], "absent_from_exchange")
        self.assertAlmostEqual(record["final"]["total_pnl"], -0.3)
        self.assertEqual(len(store.events("grid_closed_absent")), 1)
        store.close()

    def test_sync_keeps_a_pending_record_running(self):
        grids = [{"algoId": "algo-9", "algoClOrdId": "client-9", "instId": "BTC-USDT"}]
        store = self.store()
        store.put("grid", "client-9", {"id": "client-9", "state": "running",
                                       "symbol": self.policy["symbol"], "algo_id": "algo-9"})
        result = sync(store, GridExchange(grids=grids), self.policy)
        self.assertEqual(result["closed"], [])
        self.assertEqual(store.get("grid", "client-9")["state"], "running")
        store.close()

    def test_stop_without_a_pending_grid_converges_the_record(self):
        store = self.store(regime="trending")
        store.put("grid", "client-1", {"id": "client-1", "state": "running",
                                       "symbol": self.policy["symbol"], "algo_id": "algo-1"})
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            result = stop_grid(store, GridExchange(grids=[]), self.config, self.policy, confirm=True)
        self.assertEqual(result["action"], "hold")
        self.assertEqual([item["id"] for item in result["closed"]], ["client-1"])
        self.assertEqual(store.get("grid", "client-1")["state"], "closed")
        store.close()

    def test_a_successful_stop_converges_the_record_immediately(self):
        grids = [{"algoId": "algo-1", "algoClOrdId": "client-1", "instId": "BTC-USDT"}]
        store = self.store(regime="trending")
        store.put("grid", "client-1", {"id": "client-1", "state": "running",
                                       "symbol": self.policy["symbol"], "algo_id": "algo-1"})
        with patch.dict(os.environ, {"TRADING_GRID_ENABLE_LIVE": "YES"}):
            result = stop_grid(store, GridExchange(grids=grids), self.config, self.policy, confirm=True)
        self.assertEqual(result["action"], "stopped")
        record = store.get("grid", "client-1")
        self.assertEqual(record["state"], "closed")
        self.assertEqual(record["close_reason"], "stopped")
        store.close()

    def test_doctor_reports_the_blocking_reason(self):
        store = self.store(regime="high_volatility")
        report = doctor(store, GridExchange(), self.config, self.policy)
        self.assertEqual(report["checks"]["exchange"], "ok")
        self.assertEqual(report["action"], "hold")
        self.assertFalse(report["live_enabled"])
        store.close()


if __name__ == "__main__":
    unittest.main()
