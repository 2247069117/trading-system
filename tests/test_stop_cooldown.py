"""A stop-out must cool the symbol down before the next entry (issue #27).

The existing `cooldown_seconds` rule only blocks a repeat of the *same*
symbol+direction proposal within 30 minutes of a submission. It says nothing
about the outcome: a symbol whose long was just taken out by its protective stop
could be re-proposed on the very next scan, which is precisely when a re-entry is
most likely to be a whipsaw.

This module classifies stop-outs and blocks re-entry for
`stop_out_cooldown_seconds`. The classifier is evidence-based because the exit
reason alone is not enough: the executor records `stop_loss` only when its own
soft stop fires. When the exchange-native stop triggers first the position is
simply gone on the next tick and the execution closes as `exchange_flat` with no
strategy-issued close order. Every real stop-out in this deployment (SOL long
2026-09-08 -0.228 USDT, XRP long 2026-09-09 -0.242 USDT) took that second path,
so matching `stop_loss` alone would have blocked nothing at all.

The rule is deterministic and model-free: it reads local execution records and
never places, cancels or sizes anything.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, digest
from executor import Engine
from support import base_config, clear_env, restore_env
from stop_cooldown import (DEFAULT_STOP_OUT_COOLDOWN_SECONDS, classify, evaluate,
                           history, latest_stop_out, window)
from supervisor import Supervisor

FOUR_HOURS = 14400
SYMBOL = "SOL-USDT-SWAP"


class StopCooldownTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.config = base_config(stop_out_cooldown_seconds=FOUR_HOURS)

    def closed_execution(self, *, state="closed", exit_reason=None, orders=(), closed_at=None,
                         symbol=SYMBOL, direction="long", execution_id=None, proposal_id=None):
        execution = {
            "id": execution_id or ("e" * 31 + "1"),
            "proposal_id": proposal_id or ("p" * 31 + "1"),
            "state": state, "created_at": time.time() - 7200,
            "closed_at": time.time() if closed_at is None else closed_at,
            "entry_price": 103.07, "plan": {"stop_price": 102.21},
            "proposal": {"symbol": symbol, "direction": direction},
            "orders": list(orders),
        }
        if exit_reason:
            execution["exit_reason"] = exit_reason
        return execution

    def trade_result(self, execution, exit_reason=None, net_pnl=-0.228, estimated=False):
        return {"proposal_id": execution["proposal_id"], "symbol": execution["proposal"]["symbol"],
                "direction": execution["proposal"]["direction"],
                "exit_reason": exit_reason or execution.get("exit_reason") or "unknown",
                "net_pnl": net_pnl, "estimated": estimated,
                "closed_at": execution.get("closed_at")}

    # ---------------------------------------------------------------- classifier

    def test_exchange_flat_without_a_strategy_close_is_a_stop_out(self):
        """The production signature: native stop fires, no strategy close order."""
        execution = self.closed_execution(exit_reason="exchange_flat")
        value = classify(execution, self.trade_result(execution, "exchange_flat"))
        self.assertTrue(value["stop_out"])
        self.assertEqual(value["evidence"], "exchange_native_stop")
        self.assertEqual(value["symbol"], SYMBOL)

    def test_executor_soft_stop_is_a_stop_out(self):
        execution = self.closed_execution(exit_reason="stop_loss")
        value = classify(execution, self.trade_result(execution, "stop_loss"))
        self.assertTrue(value["stop_out"])
        self.assertEqual(value["evidence"], "executor_stop")

    def test_exchange_flat_after_a_partial_strategy_close_is_not_a_stop_out(self):
        """tp1 then flat: the remainder may have been stopped, but fills cannot say so.

        Not blocking is the conservative direction when the evidence is ambiguous;
        a wrong block suppresses a valid trade, and this record cannot distinguish
        the two cases.
        """
        execution = self.closed_execution(exit_reason="exchange_flat",
                                          orders=[{"reason": "tp1", "client_id": "c1"}])
        value = classify(execution, self.trade_result(execution, "exchange_flat"))
        self.assertFalse(value["stop_out"])
        self.assertEqual(value["evidence"], "exchange_flat_partial_strategy_close")

    def test_strategy_issued_closes_are_not_stop_outs(self):
        for reason in ("tp1", "tp2", "time_reduce", "time_close", "circuit_breaker",
                       "daily_drawdown", "unprotected"):
            with self.subTest(reason=reason):
                execution = self.closed_execution(exit_reason=reason,
                                                  orders=[{"reason": reason}])
                value = classify(execution, self.trade_result(execution, reason))
                self.assertFalse(value["stop_out"])
                self.assertEqual(value["evidence"], "strategy_close:" + reason)

    def test_emergency_kill_switch_is_not_a_stop_out(self):
        """A 3% adverse-move circuit breaker is not a statement about the thesis.

        It is followed by the halt/heartbeat recovery path, and widening the block
        to it would suppress re-entries whose setup was never invalidated.
        """
        execution = self.closed_execution(exit_reason="emergency",
                                          orders=[{"reason": "emergency"}])
        value = classify(execution, self.trade_result(execution, "emergency"))
        self.assertFalse(value["stop_out"])

    def test_result_exit_reason_wins_over_the_execution_record(self):
        # The settled result is the authoritative record once it exists.
        execution = self.closed_execution(exit_reason="exchange_flat")
        result = self.trade_result(execution, "tp2")
        self.assertFalse(classify(execution, result)["stop_out"])

    def test_execution_close_time_anchors_the_window(self):
        """The engine's own close time starts the window, not settlement bookkeeping.

        Settlement can lag by up to `settlement_gap_seconds`, so anchoring on the
        trade result's timestamp would keep the block open well past its window.
        """
        execution = self.closed_execution(exit_reason="exchange_flat", closed_at=1788874620.0)
        result = self.trade_result(execution, "exchange_flat")
        result["closed_at"] = "2026-09-09T14:00:00+00:00"
        value = classify(execution, result)
        self.assertAlmostEqual(value["closed_at"], 1788874620.0, places=0)

    def test_an_iso_execution_close_time_is_parsed(self):
        execution = self.closed_execution(exit_reason="exchange_flat")
        execution["closed_at"] = "2026-09-08T13:37:00+00:00"
        self.assertAlmostEqual(classify(execution, {})["closed_at"], 1788874620.0, places=0)

    def test_a_result_timestamp_is_the_fallback(self):
        execution = self.closed_execution(exit_reason="exchange_flat")
        execution.pop("closed_at")
        result = self.trade_result(execution, "exchange_flat")
        result["closed_at"] = "2026-09-08T13:37:00+00:00"
        self.assertAlmostEqual(classify(execution, result)["closed_at"], 1788874620.0, places=0)

    # -------------------------------------------------------------------- gate

    def test_entry_is_blocked_inside_the_window(self):
        execution = self.closed_execution(exit_reason="exchange_flat", closed_at=time.time() - 600)
        self.store.put("execution", execution["id"], execution)
        gate = evaluate(self.store, {"symbol": SYMBOL, "direction": "long"}, self.config)
        self.assertTrue(gate["blocked"])
        self.assertEqual(gate["reason"], "stop_out_cooldown")
        self.assertEqual(gate["cooldown_seconds"], FOUR_HOURS)
        self.assertIn("exchange_native_stop", gate["detail"])

    def test_entry_is_allowed_after_the_window(self):
        execution = self.closed_execution(exit_reason="exchange_flat",
                                          closed_at=time.time() - FOUR_HOURS - 60)
        self.store.put("execution", execution["id"], execution)
        gate = evaluate(self.store, {"symbol": SYMBOL, "direction": "long"}, self.config)
        self.assertFalse(gate["blocked"])
        self.assertEqual(gate["reason"], "stop_out_cooldown_elapsed")

    def test_the_block_is_per_symbol(self):
        execution = self.closed_execution(exit_reason="exchange_flat", closed_at=time.time() - 600)
        self.store.put("execution", execution["id"], execution)
        gate = evaluate(self.store, {"symbol": "ETH-USDT-SWAP", "direction": "long"}, self.config)
        self.assertFalse(gate["blocked"])
        self.assertEqual(gate["reason"], "no_stop_out_on_record")

    def test_a_zero_window_disables_the_rule(self):
        execution = self.closed_execution(exit_reason="exchange_flat", closed_at=time.time() - 60)
        self.store.put("execution", execution["id"], execution)
        gate = evaluate(self.store, {"symbol": SYMBOL, "direction": "long"},
                        {**self.config, "stop_out_cooldown_seconds": 0})
        self.assertFalse(gate["blocked"])
        self.assertEqual(gate["reason"], "stop_out_cooldown_disabled")

    def test_a_missing_key_falls_back_to_the_default_window(self):
        config = {key: value for key, value in self.config.items()
                  if key != "stop_out_cooldown_seconds"}
        self.assertEqual(window(config), DEFAULT_STOP_OUT_COOLDOWN_SECONDS)

    def test_a_malformed_window_does_not_disable_the_rule(self):
        # A typo must not silently remove a safety gate.
        self.assertEqual(window({**self.config, "stop_out_cooldown_seconds": "soon"}),
                         DEFAULT_STOP_OUT_COOLDOWN_SECONDS)
        self.assertEqual(window({**self.config, "stop_out_cooldown_seconds": None}),
                         DEFAULT_STOP_OUT_COOLDOWN_SECONDS)
        self.assertEqual(window({**self.config, "stop_out_cooldown_seconds": -5}), 0)

    def test_only_closed_executions_are_classified(self):
        """A live position is not a stop-out, and its history is not consumed."""
        active = self.closed_execution(state="active", closed_at=None)
        active.pop("closed_at")
        self.store.put("execution", active["id"], active)
        self.assertEqual(history(self.store), [])
        gate = evaluate(self.store, {"symbol": SYMBOL, "direction": "long"}, self.config)
        self.assertFalse(gate["blocked"])

    def test_the_latest_stop_out_decides(self):
        older = self.closed_execution(exit_reason="exchange_flat", closed_at=time.time() - 30000,
                                      execution_id="a" * 32, proposal_id="q" * 31 + "1")
        newer = self.closed_execution(exit_reason="stop_loss", closed_at=time.time() - 300,
                                      execution_id="b" * 32, proposal_id="r" * 31 + "1")
        self.store.put("execution", older["id"], older)
        self.store.put("execution", newer["id"], newer)
        latest = latest_stop_out(self.store, SYMBOL)
        self.assertEqual(latest["evidence"], "executor_stop")
        self.assertEqual(latest["execution_id"], newer["id"])

    # ---------------------------------------------------------- supervisor wiring

    def submit_only(self):
        supervisor = object.__new__(Supervisor)
        supervisor.store = self.store
        supervisor.config = self.config
        supervisor.engine = Engine(self.store, None, self.config)
        return supervisor

    def proposal(self, proposal_id="c" * 32, symbol=SYMBOL, direction="long"):
        return {"schema_version": 2, "proposal_id": proposal_id, "snapshot_id": "d" * 32,
                "created_at": "2026-09-15T00:00:00+00:00", "symbol": symbol,
                "direction": direction, "condition": "A", "signal_strength": "medium",
                "entry_price": 103.0, "stop_loss": 102.0, "tp1": 106.0, "tp2": 108.0,
                "leverage": 2, "risk_pct": 0.002, "supporting_evidence": ["x"],
                "counter_evidence": ["y"]}

    def test_submit_marks_the_stop_out_rejection(self):
        execution = self.closed_execution(exit_reason="exchange_flat", closed_at=time.time() - 600)
        self.store.put("execution", execution["id"], execution)
        self.store.put("snapshot", "d" * 32,
                       {"snapshot_id": "d" * 32, "price": 103.0, "symbol": SYMBOL},
                       immutable=True)
        supervisor = self.submit_only()
        with patch("supervisor.evaluate", return_value={"ok": True, "errors": []}):
            record = supervisor.submit(self.proposal())
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "rejected")
        self.assertEqual(record["rejection"], "stop_out_cooldown")
        detail = record["stop_out_cooldown"]
        self.assertEqual(detail["reason"], "stop_out_cooldown")
        self.assertEqual(detail["stop_out"]["evidence"], "exchange_native_stop")
        # A stop-out rejection is a technical rejection, not a reviewed signal:
        # it must not itself become a cooldown source.
        self.assertFalse(Supervisor._cooldown_source(record))

    def test_submit_allows_a_clean_symbol(self):
        execution = self.closed_execution(exit_reason="tp2", orders=[{"reason": "tp2"}],
                                          closed_at=time.time() - 600)
        self.store.put("execution", execution["id"], execution)
        self.store.put("snapshot", "d" * 32,
                       {"snapshot_id": "d" * 32, "price": 103.0, "symbol": SYMBOL},
                       immutable=True)
        supervisor = self.submit_only()
        with patch("supervisor.evaluate", return_value={"ok": True, "errors": []}):
            record = supervisor.submit(self.proposal())
        self.assertEqual(record["state"], "pending")


if __name__ == "__main__":
    unittest.main()
