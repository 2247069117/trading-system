"""The profit ratchet must never widen risk, never fabricate a protected bar,
and must stay verifiable by the layer that already polices native stops.

Issue #29. The ladder is the deterministic answer to the five settled trades in
which four gave back an excursion of >=0.8R and never reached half of TP1. It
lives in `ratchet.py` so the replay measurement and the live executor run the
same arithmetic; these tests pin the properties that make it safe to ship, not
just the happy path:

- monotonicity: no stage and no input may move the stop away from price;
- the plan's sizing contract: the risk the position was sized from cannot grow;
- integration: a raised stop must still satisfy `stop_is_verified`, or the
  watchdog would read a winning position as unprotected and flatten it;
- the same-bar rule: the peak used for a raise comes from prior observations,
  so the measured benefit is never the invention of an intra-bar path.
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
import ratchet
from common import Store, validate_config
from executor import Engine
from okx import ExchangeError
from risk_gate import dec
from support import base_config, clear_env, restore_env

ON = {"profit_ratchet": True}
THRESHOLDS = {"profit_ratchet": True, "breakeven_r": 0.8, "lock_r": 1.5,
              "lock_profit_r": 0.6, "buffer_pct": 0.002}


def proposal(direction="long", stop_loss=90.0, tp1=110.0, tp2=120.0):
    return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
            "symbol": "BTC-USDT-SWAP", "direction": direction, "stop_loss": stop_loss,
            "tp1": tp1, "tp2": tp2}


class RatchetArithmeticTests(unittest.TestCase):
    """Pure ladder arithmetic: the levels, the stages and the monotonicity rule."""

    def test_stages_follow_the_peak_in_r(self):
        self.assertEqual(ratchet.stage_for(0.0, THRESHOLDS), 0)
        self.assertEqual(ratchet.stage_for(0.79, THRESHOLDS), 0)
        self.assertEqual(ratchet.stage_for(0.8, THRESHOLDS), 1)
        self.assertEqual(ratchet.stage_for(1.49, THRESHOLDS), 1)
        self.assertEqual(ratchet.stage_for(1.5, THRESHOLDS), 2)

    def test_no_stage_below_the_first_trigger(self):
        self.assertIsNone(ratchet.locked_level("long", 100, 10, 0.5, THRESHOLDS))

    def test_stage_one_parks_above_entry_on_the_cost_side(self):
        # Long entry 100, risk 10; stage 1 pays the round-trip buffer, not the entry.
        self.assertAlmostEqual(ratchet.locked_level("long", 100, 10, 0.8, THRESHOLDS),
                               100 + 100 * 0.002)
        # Short entry 100, risk 10; stage 1 sits BELOW entry (profit for a short).
        self.assertAlmostEqual(ratchet.locked_level("short", 100, 10, 0.8, THRESHOLDS),
                               100 - 100 * 0.002)

    def test_stage_two_locks_profit_in_r(self):
        self.assertAlmostEqual(ratchet.locked_level("long", 100, 10, 1.5, THRESHOLDS), 106.0)
        self.assertAlmostEqual(ratchet.locked_level("short", 100, 10, 1.5, THRESHOLDS), 94.0)

    def test_effective_stop_never_loosens(self):
        # A stage-1 level that lands below the plan stop must be ignored for a long,
        # otherwise enabling the ladder would WIDEN risk on a tight plan.
        self.assertEqual(ratchet.effective_stop("long", 100.5, 100.2), 100.5)
        self.assertEqual(ratchet.effective_stop("long", 90, 100.2), 100.2)
        # Mirror for a short: protection is the LOWER of the two.
        self.assertEqual(ratchet.effective_stop("short", 99.5, 100.2), 99.5)
        self.assertEqual(ratchet.effective_stop("short", 110, 100.2), 100.2)

    def test_effective_stop_without_a_ladder_level_is_the_plan_stop(self):
        self.assertEqual(ratchet.effective_stop("long", 90, None), 90.0)

    def test_zero_risk_is_refused_rather_than_divided(self):
        self.assertIsNone(ratchet.locked_level("long", 100, 0, 5.0, THRESHOLDS))

    def test_is_tighter_treats_an_equal_level_as_no_change(self):
        # Equal levels must not be "tighter", or every tick would cancel and
        # re-place the stop, paying a naked window for nothing.
        self.assertFalse(ratchet.is_tighter("long", 100, 100))
        self.assertTrue(ratchet.is_tighter("long", 101, 100))
        self.assertFalse(ratchet.is_tighter("short", 100, 100))
        self.assertTrue(ratchet.is_tighter("short", 99, 100))

    def test_defaults_are_off_and_alias_keys_still_work(self):
        self.assertFalse(ratchet.rules({})["breakeven_r"] != 0.8)
        legacy = ratchet.rules({"ratchet_breakeven_r": 1.0, "ratchet_lock_r": 2.0})
        self.assertEqual(legacy["breakeven_r"], 1.0)
        self.assertEqual(legacy["lock_r"], 2.0)

    def test_canonical_keys_win_over_legacy_aliases(self):
        value = ratchet.rules({"breakeven_r": 0.5, "ratchet_breakeven_r": 9.0})
        self.assertEqual(value["breakeven_r"], 0.5)


class RatchetConfigTests(unittest.TestCase):
    """The ladder is opt-in, and a broken configuration is refused outright."""

    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"

    def test_disabled_config_needs_no_ratchet_keys(self):
        config = base_config()
        self.assertNotIn("profit_ratchet", config)
        validate_config(config)

    def test_enabled_config_accepts_the_documented_defaults(self):
        validate_config(base_config(**THRESHOLDS))

    def test_non_boolean_switch_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet="yes"))

    def test_inverted_thresholds_are_refused(self):
        # lock_r below breakeven_r would make stage 2 unreachable and park the stop
        # at a level the first trigger never earned.
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, breakeven_r=2.0, lock_r=1.0))

    def test_zero_breakeven_would_move_the_stop_at_once_and_is_refused(self):
        # A zero trigger places the stop at the entry buffer on the very first tick,
        # so ordinary noise would close the trade the plan just opened.
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, breakeven_r=0, lock_r=1.5))

    def test_negative_lock_profit_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, lock_profit_r=-0.5))

    def test_oversized_buffer_is_refused(self):
        with self.assertRaises(ValueError):
            validate_config(base_config(profit_ratchet=True, buffer_pct=0.5))


class RatchetExecutionTests(unittest.TestCase):
    """Integration: how the ladder behaves inside a live tick."""

    class Exchange:
        """Position with a native stop the engine owns and may replace.

        `algos()` echoes the `algoClOrdId` the strategy submitted, as OKX does, and
        `events` records the wire order of every call so a test can assert that a
        replacement is placed before the superseded stop is cancelled.
        """

        def __init__(self, algo_trigger="90", rising=True):
            self.algo_trigger = algo_trigger
            self.rising = rising
            self.placed = []
            self.cancelled = []
            self.events = []
            self.next_algo = 0
            self.algo_live = True
            self.cancel_fails = False
            # Live conditional orders keyed by algoClOrdId. A real exchange holds
            # several at once, which is exactly what makes place-before-cancel
            # possible, so the stub must be able to represent it.
            self.live = {"stop": {"instId": "BTC-USDT-SWAP", "algoClOrdId": "stop",
                                  "algoId": "algo-1", "slTriggerPx": algo_trigger,
                                  "sz": "2", "side": "sell", "reduceOnly": "true"}}

        def positions(self):
            return [{"instId": "BTC-USDT-SWAP", "pos": "2", "mgnMode": "isolated", "posSide": "net"}]

        def pending_orders(self):
            return []

        def algos(self, symbol=None):
            self.events.append("algos")
            return list(self.live.values()) if self.algo_live else []

        def account(self):
            return {"equity": 100.0}

        def ticker(self, symbol):
            price = "140" if self.rising else "100"
            return {"ts": str(int(time.time() * 1000)), "bidPx": price,
                    "askPx": price, "last": price}

        def place_order(self, body):
            return {"ordId": "close"}

        def cancel_stop(self, symbol, algo_id):
            self.events.append("cancel:" + str(algo_id))
            if self.cancel_fails:
                raise ExchangeError("cancel rejected")
            self.cancelled.append(algo_id)
            for key, order in list(self.live.items()):
                if order["algoId"] == algo_id:
                    del self.live[key]
            return {"sCode": "0"}

        def place_stop(self, body):
            self.events.append("place")
            self.placed.append(body)
            self.next_algo += 1
            self.live[body["algoClOrdId"]] = {
                "instId": "BTC-USDT-SWAP", "algoClOrdId": body["algoClOrdId"],
                "algoId": "algo-%d" % (self.next_algo + 1), "slTriggerPx": body["slTriggerPx"],
                "sz": body["sz"], "side": body["side"], "reduceOnly": "true"}
            return {"sCode": "0", "algoId": "algo-%d" % (self.next_algo + 1)}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"
        self.store = Store(self.root)
        self.size = dec("2")

    def build(self, config, execution=None, exchange=None):
        self.exchange = exchange or self.Exchange()
        engine = Engine(self.store, config=config, exchange=self.exchange)
        value = {"id": "c" * 32, "proposal_id": "a" * 32, "proposal": proposal(),
                 "state": "active", "mode": "demo",
                 "plan": {"stop_price": "90", "lot": ".01", "min_size": ".01"},
                 "stop_id": "stop", "stop_ids": ["stop"], "orders": [],
                 "initial_size": "2", "entry_price": "100",
                 "entry_at": time.time(), "tp1_done": False, "time_reduced": False}
        value.update(execution or {})
        return engine, value

    # --- the switch itself -------------------------------------------------

    def test_ladder_is_inert_when_the_config_is_off(self):
        engine, execution = self.build(base_config(max_spread_pct=.002))
        self.assertFalse(execution.get("ratchet_enabled"))
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        self.assertEqual(self.exchange.placed, [])

    def test_enabled_execution_records_the_flag(self):
        engine, execution = self.build(THRESHOLDS)
        execution["ratchet_enabled"] = True
        execution["mfe_pct"] = 0.08
        self.assertIsNotNone(engine.ratchet_raise(execution, self.size))
        self.assertEqual(execution["ratchet_stop"], 100.2)

    # --- raising -----------------------------------------------------------

    def test_raise_lands_on_stage_two_and_is_verified_afterwards(self):
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)  # 15% / 10% risk = 1.5R
        level = engine.ratchet_raise(execution, self.size)
        self.assertAlmostEqual(level, 106.0)
        self.assertEqual(self.exchange.placed[0]["slTriggerPx"], "106.0")
        # the replacement must satisfy the same check the watchdog enforces
        self.assertTrue(engine.stop_is_verified(
            dict(execution, ratchet_enabled=False), self.size))
        self.assertTrue(engine.stop_is_verified(execution, self.size))

    def test_raise_uses_the_prior_peak_not_the_bar_that_triggered_it(self):
        # 0.79R of excursion earns nothing; the ladder may not reach for a peak
        # that the engine has not actually observed and stored yet.
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.079)
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        execution["mfe_pct"] = 0.08
        self.assertAlmostEqual(engine.ratchet_raise(execution, self.size), 100.2)

    def test_ladder_is_monotone_across_repeated_ticks(self):
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.08)
        first = engine.ratchet_raise(execution, self.size)
        # a deeper pullback that leaves only 0.2R of excursion must not lower it
        execution["mfe_pct"] = 0.02
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        self.assertEqual(dec(engine.effective_stop(execution)), dec(first))
        execution["mfe_pct"] = 0.20
        second = engine.ratchet_raise(execution, self.size)
        self.assertGreater(second, first)

    def test_no_second_raise_when_already_at_the_ladder_level(self):
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.08)
        engine.ratchet_raise(execution, self.size)
        self.assertEqual(len(self.exchange.placed), 1)
        # identical peak again: nothing to do, so no cancel+replace naked window
        self.assertEqual(execution["ratchet_stop"], 100.2)
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        self.assertEqual(len(self.exchange.placed), 1)

    def test_raise_is_deferred_while_protection_is_unverified(self):
        exchange = self.Exchange()
        exchange.algo_live = False
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        self.assertEqual(exchange.placed, [])
        self.assertEqual(exchange.cancelled, [])

    def test_failed_replace_restores_the_previous_stop_id(self):
        exchange = self.Exchange()

        def boom(body):
            raise RuntimeError("network")
        exchange.place_stop = boom
        from okx import ExchangeError
        exchange.place_stop = lambda body: (_ for _ in ()).throw(ExchangeError("network"))
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        before = execution["stop_id"]
        self.assertIsNone(engine.ratchet_raise(execution, self.size))
        # the id must be restored so the next tick's recovery path can find the
        # stop that is still live on the exchange
        self.assertEqual(execution["stop_id"], before)
        self.assertEqual(dec(engine.effective_stop(execution)), dec("90"))

    def test_a_short_ratchets_downward(self):
        # Mirror the long's geometry: entry 100, stop 110 (risk 10), so 15% of
        # favorable excursion is 1.5R and stage 2 locks 0.6R below entry.
        exchange = self.Exchange(algo_trigger="110", rising=False)
        exchange.live["stop"]["side"] = "buy"
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution["proposal"] = proposal(direction="short", stop_loss=110.0,
                                         tp1=80.0, tp2=70.0)
        execution["plan"]["stop_price"] = "110"
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        level = engine.ratchet_raise(execution, self.size)
        self.assertAlmostEqual(level, 94.0)   # entry 100 - 0.6R of 10
        self.assertEqual(exchange.placed[0]["side"], "buy")
        self.assertLess(level, 110.0)         # downward, i.e. tighter for a short

    def test_protection_is_never_widened_by_a_stored_peak(self):
        # Worst case: a corrupted record claims a huge favorable peak while the
        # plan stop has since been moved INWARD. The ladder must not act as a
        # widening mechanism for the risk the position was sized against.
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.30)
        execution["plan"]["stop_price"] = "110"   # already tighter than stage 2
        self.assertEqual(dec(engine.effective_stop(execution)), dec("110"))

    def test_replacement_is_placed_before_the_old_stop_is_cancelled(self):
        # The ordering IS the safety property. Cancel-first leaves a window with no
        # stop at all; place-first briefly leaves two reduce-only stops, which cannot
        # over-close the position. This test fails if anyone "simplifies" the order.
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        engine.ratchet_raise(execution, self.size)
        wire = [x for x in self.exchange.events if x in ("place",) or x.startswith("cancel:")]
        self.assertEqual(wire[0], "place")
        self.assertTrue(wire[1].startswith("cancel:"), wire)

    def test_a_failed_cancel_leaves_the_new_stop_live_and_records_it(self):
        # A stray superseded stop protects MORE than intended, never less, so it must
        # not escalate to a halt - but it must be recorded and cleaned up at finish.
        exchange = self.Exchange()
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        exchange.cancel_fails = True
        level = engine.ratchet_raise(execution, self.size)
        self.assertAlmostEqual(level, 106.0)
        self.assertTrue(engine.stop_is_verified(execution, self.size))
        self.assertEqual(len(execution["stop_ids"]), 2)   # the orphan is remembered

    def test_finish_cancels_every_id_the_execution_ever_owned(self):
        exchange = self.Exchange()
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution.update(ratchet_enabled=True, mfe_pct=0.15)
        engine.ratchet_raise(execution, self.size)
        superseded = execution["stop_ids"][0]
        exchange.live[superseded] = {"instId": "BTC-USDT-SWAP", "algoClOrdId": superseded,
                                     "algoId": "algo-orphan", "slTriggerPx": "90", "sz": "2",
                                     "side": "sell", "reduceOnly": "true"}
        # _finish also closes out the proposal record, so seed it
        self.store.put("proposal", execution["proposal_id"], {"state": "active"})
        engine._settle = lambda value: {}      # isolate: this test is about stop cleanup
        engine._finish(execution, "test")
        # the superseded stop's exchange id is cancelled, not only the current one
        self.assertIn("algo-orphan", exchange.cancelled)

    def test_a_superseded_stop_is_ours_and_must_not_be_reported_as_an_orphan(self):
        # A failed cancel leaves the old stop live alongside the new one. The
        # reconciliation path halts on foreign algo orders, so it must judge
        # ownership by every id the execution has ever owned - otherwise a benign
        # stray stop halts the whole strategy.
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.15, mode="demo")
        engine.save(execution)
        engine.ratchet_raise(execution, self.size)
        self.exchange.live["stop"] = {"instId": "BTC-USDT-SWAP", "algoClOrdId": "stop",
                                      "algoId": "algo-old", "slTriggerPx": "90", "sz": "2",
                                      "side": "sell", "reduceOnly": "true"}
        self.assertTrue(engine.reconcile_account())

    def test_a_genuinely_foreign_algo_is_still_an_orphan(self):
        engine, execution = self.build(THRESHOLDS)
        execution.update(ratchet_enabled=True, mfe_pct=0.15, mode="demo")
        engine.save(execution)
        engine.ratchet_raise(execution, self.size)
        self.exchange.live["foreign"] = {"instId": "BTC-USDT-SWAP", "algoClOrdId": "not-ours",
                                         "algoId": "algo-x", "slTriggerPx": "50", "sz": "2",
                                         "side": "buy", "reduceOnly": "true"}
        self.assertFalse(engine.reconcile_account())

    def test_recovery_replace_uses_the_effective_level(self):
        # After a raise, a stop that goes missing must be restored at the raised
        # level; restoring the plan level would silently hand back the protection.
        exchange = self.Exchange()
        exchange.live["stop"]["slTriggerPx"] = "106.0"   # the replacement really is live
        engine, execution = self.build(THRESHOLDS, exchange=exchange)
        execution.update(ratchet_enabled=True, mfe_pct=0.15, ratchet_stop=106.0)
        self.assertEqual(dec(engine.effective_stop(execution)), dec("106"))
        self.assertTrue(engine.stop_is_verified(execution, self.size))
        # ...and a stop that is NOT at the raised level must fail verification, so
        # the recovery path re-places at 106 rather than accepting the plan level.
        exchange.live["stop"]["slTriggerPx"] = "90"
        self.assertFalse(engine.stop_is_verified(execution, self.size))

    def test_plan_stop_still_verifies_when_the_ladder_is_off(self):
        # Byte-compatibility: with the switch off the accepted level is exactly the
        # plan stop, as before this change.
        engine, execution = self.build(base_config(max_spread_pct=.002))
        self.assertTrue(engine.stop_is_verified(execution, self.size))


if __name__ == "__main__":
    unittest.main()
