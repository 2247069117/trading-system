"""A late supervisor heartbeat must not flatten a position that carries a native stop.

Issue #24: every halt was treated as an immediate market close, so two positions
were flattened mid-move for no market reason while their exchange-native stop was
already live. Heartbeat halts are now tagged and hold the position instead.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store
from executor import Engine
from support import base_config, clear_env, restore_env
from watchdog import transient_failure


def proposal(direction="long"):
    return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
            "symbol": "BTC-USDT-SWAP", "direction": direction,
            "stop_loss": 90.0, "tp1": 110.0, "tp2": 120.0}


class ProtectedExchange:
    """Exchange stub with an open position and the strategy's native stop attached."""

    def __init__(self, size="2"):
        self.size = size
        self.close_requests = []

    def positions(self):
        return [{"instId": "BTC-USDT-SWAP", "pos": self.size,
                 "mgnMode": "isolated", "posSide": "net"}]

    def pending_orders(self):
        return []

    def algos(self, symbol=None):
        return [{"instId": "BTC-USDT-SWAP", "algoClOrdId": "stop", "slTriggerPx": "90",
                 "sz": self.size, "side": "sell", "reduceOnly": "true"}]

    def account(self):
        return {"equity": 100.0}

    def ticker(self, symbol):
        return {"ts": str(int(time.time() * 1000)), "bidPx": "100",
                "askPx": "100.01", "last": "100"}

    def place_order(self, body):
        self.close_requests.append(body)
        return {"ordId": "close"}

    def place_stop(self, body):
        raise AssertionError("protection is already verified; no new stop expected")


class HeartbeatHaltTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
        self.config = base_config(max_spread_pct=.002, close_at_hours=24, reduce_at_hours=12,
                                  emergency_move_pct=.05, daily_drawdown_pct=.1)
        self.proposal = proposal()

    def execution(self, **overrides):
        value = {"id": "c" * 32, "proposal_id": self.proposal["proposal_id"],
                 "proposal": self.proposal, "state": "active", "mode": "demo",
                 "plan": {"stop_price": "90", "lot": ".01", "min_size": ".01"},
                 "stop_id": "stop", "orders": [], "initial_size": "2", "entry_price": "100",
                 "entry_at": time.time(), "tp1_done": False, "time_reduced": False}
        value.update(overrides)
        return value

    def tick_with_halt(self, halt):
        store = Store(self.root)
        store.put("execution", "c" * 32, self.execution())
        if halt is not None:
            store.put("runtime", "halt", halt)
        exchange = ProtectedExchange()
        result = Engine(store, exchange, self.config).tick()
        return store, exchange, result

    def test_heartbeat_halt_keeps_the_position_behind_its_native_stop(self):
        store, exchange, result = self.tick_with_halt(
            {"at": "now", "reason": "stale or failed heartbeat", "kind": "heartbeat"})
        self.assertEqual(exchange.close_requests, [])
        self.assertNotIn("pending_close", result)
        self.assertEqual(result["state"], "active")
        self.assertIn("heartbeat_halt_held", result)
        self.assertEqual(len(store.events("position_held_during_heartbeat_halt")), 1)
        store.close()

    def test_risk_halts_still_flatten_the_position(self):
        store, exchange, result = self.tick_with_halt(
            {"at": "now", "reason": "daily equity drawdown limit reached", "kind": "drawdown"})
        self.assertEqual(len(exchange.close_requests), 1)
        self.assertNotIn("heartbeat_halt_held", result)
        self.assertEqual(result["pending_close"]["reason"], "circuit_breaker")
        store.close()

    def test_halt_without_a_kind_keeps_failing_closed(self):
        # Halts written by older code carry no kind: unknown must never mean "hold".
        store, exchange, _ = self.tick_with_halt({"at": "now", "reason": "operator halt"})
        self.assertEqual(len(exchange.close_requests), 1)
        store.close()

    def test_the_hold_is_recorded_only_once_per_execution(self):
        store, exchange, _ = self.tick_with_halt(
            {"at": "now", "reason": "missing heartbeat", "kind": "heartbeat"})
        Engine(store, exchange, self.config).tick()
        self.assertEqual(len(store.events("position_held_during_heartbeat_halt")), 1)
        store.close()

    def test_watchdog_tags_heartbeat_halts(self):
        os.environ["TRADING_WATCHDOG_FAILURE_THRESHOLD"] = "1"
        store = Store(self.root)
        result = transient_failure(store, self.root, self.config, "heartbeat",
                                   "supervisor_heartbeat", "stale or failed heartbeat",
                                   {"age_seconds": 400})
        self.assertTrue(result["halted"])
        halt = store.get("runtime", "halt") or {}
        self.assertEqual(halt["kind"], "heartbeat")
        self.assertEqual(halt["reason"], "stale or failed heartbeat")
        store.close()


if __name__ == "__main__":
    unittest.main()
