"""The entry path must record the book it decided against.

`estimated_cost_fraction` charges an estimated slippage, and that estimate decides
borderline R:R verdicts (`calculate_rr` counts cost twice, so it moves the entry
boundary). An estimate with no feedback path can never stop being a guess - so the
engine records the quote at decision time, and `scripts/cost_report.py` reads it back
to compute realized slippage. This test proves the recording half actually happens:
without it the report silently prints `n/a` forever and the loop is decorative.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, derived_levels, digest
from executor import Engine
from risk_gate import estimated_cost_fraction
from strategy_registry import register
from support import base_config, clear_env, restore_env

SYMBOL = "BTC-USDT-SWAP"
STRATEGY_ID, VERSION = "baseline", "baseline-test"


def features():
    """Features under which condition A is genuinely `strong` for a long.

    Checked against `market.signal`: the 2% drawdown from the 24h high, RSI below 40,
    a long lower wick, and both MACD lines positive. Declaring a strength the snapshot
    does not support would be rejected as `signal_overstated`.
    """
    return {"atr": 2.0, "atr_p95": 10.0, "rsi_1h": 35.0, "rsi_4h": 60.0,
            "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 110.0, "low_24h": 90.0,
            "high_7d": 105.0, "low_7d": 88.0, "closed_4h": 100.0, "closed_1h": 100.0,
            "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}


def proposal(config=None, **overrides):
    """A proposal carrying the levels POLICY derives, not free-hand ones.

    Route B: the gate refuses any geometry other than `common.derived_levels`, so a
    fixture with hand-picked prices would be rejected as `geometry_off_policy` before it
    could ever reach the recording path these tests exercise. The levels are derived from
    the SAME config the gate will use - deriving them from an inlined copy of the policy
    is the drift this whole route exists to remove, and it failed here first: a fixture
    carrying tp1_r_mult=3.0 against a test config that fell back to the historical 2.5 was
    refused before it reached the recorder.
    """
    entry, atr = 100.0, features()["atr"]
    levels = derived_levels(entry, atr, "long", config or base_config(max_spread_pct=.002))
    value = {"schema_version": 2, "proposal_id": "a" * 32,
             "snapshot_id": "b" * 32,
             "strategy_version": VERSION, "condition": "A", "symbol": SYMBOL,
             "direction": "long", "entry_price": entry,
             "stop_loss": levels["stop_loss"], "tp1": levels["tp1"], "tp2": levels["tp2"],
             "leverage": 1, "risk_pct": 0.001,
             "signal_strength": "strong", "supporting_evidence": ["rsi_1h 35 < 40"],
             "counter_evidence": ["1h trend still down"],
             "created_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}
    value.update(overrides)
    return value


class RecordingExchange:
    """A flat account whose book is quoted, so an entry can be started."""

    def __init__(self, bid="99.99", ask="100.01", last="100"):
        self.bid, self.ask, self.last = bid, ask, last
        self.placed, self.stops, self.leverage = [], [], []

    def positions(self):
        return []

    def pending_orders(self):
        return []

    def algos(self, symbol=None):
        return []

    def account(self):
        return {"equity": 1000.0, "available": 1000.0}

    def ticker(self, symbol):
        return {"ts": str(int(time.time() * 1000)), "bidPx": self.bid,
                "askPx": self.ask, "last": self.last, "bidSz": "100", "askSz": "100"}

    def instruments(self):
        return [{"instId": SYMBOL, "state": "live", "ctType": "linear", "settleCcy": "USDT",
                 "ctValCcy": "BTC", "ctVal": "0.01", "ctMult": "1", "lotSz": "0.01",
                 "minSz": "0.01", "tickSz": "0.01", "lever": "100"}]

    def set_leverage(self, symbol, leverage):
        self.leverage.append(leverage)

    def place_order(self, body):
        self.placed.append(body)
        return {"ordId": "ord-entry"}

    def place_stop(self, body):
        self.stops.append(body)
        return {"sCode": "0", "algoId": "algo-1"}


class EntryQuoteRecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.root.joinpath("state", "config.json").write_text("{}")
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"
        self.config = base_config(max_spread_pct=.002)
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        register(self.store, STRATEGY_ID, VERSION, "c" * 64, "market-2",
                 digest(self.config), "active")
        self.now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        self.snapshot = {"snapshot_id": "b" * 32, "symbol": SYMBOL, "created_at": self.now,
                         "price": 100.0, "funding": 0.0, "features": features()}

    def run_start(self, p=None, exchange=None, snapshot=None):
        exchange = exchange or RecordingExchange()
        p = p or proposal(self.config)
        record = {"proposal": p, "state": "approved", "hash": digest(p),
                  "approved_at": time.time(), "policy_hash": digest(self.config),
                  "strategy_id": STRATEGY_ID, "strategy_version": VERSION}
        engine = Engine(self.store, config=self.config, exchange=exchange)
        error = None
        try:
            engine.start(record, snapshot if snapshot is not None else self.snapshot)
        except Exception as exc:          # downstream order flow may fail; the record is
            error = exc                    # persisted BEFORE the network request
        stored = [e for e in self.store.all("execution")]
        return exchange, (stored[-1] if stored else None), error

    def test_the_decision_quote_is_recorded(self):
        exchange, execution, error = self.run_start(exchange=RecordingExchange(bid="99.99",
                                                                               ask="100.01",
                                                                               last="100"))
        self.assertIsNotNone(execution, "no execution was persisted (%s)" % error)
        quote = execution.get("entry_quote")
        self.assertIsNotNone(quote, "entry_quote missing: slippage can never be measured")
        self.assertEqual(float(quote["bid"]), 99.99)
        self.assertEqual(float(quote["ask"]), 100.01)
        self.assertEqual(float(quote["last"]), 100.0)

    def test_the_effective_cost_fraction_is_recorded(self):
        # Recorded so a later change to the model does not retroactively rewrite what a
        # past entry was judged against.
        _, execution, error = self.run_start()
        self.assertIsNotNone(execution, "no execution was persisted (%s)" % error)
        self.assertAlmostEqual(execution["entry_cost_fraction"],
                              estimated_cost_fraction(self.config))

    def test_the_recorded_quote_makes_slippage_computable(self):
        # The point of the whole exercise: mid from `entry_quote` plus the settled
        # `avg_entry_price` gives realized slippage. This test cannot wait for a real
        # fill, so it pins the half that is known at decision time - the mid, and the
        # limit the fill is permitted to land inside.
        exchange, execution, error = self.run_start()
        self.assertIsNotNone(execution, "no execution was persisted (%s)" % error)
        quote = execution["entry_quote"]
        mid = (float(quote["bid"]) + float(quote["ask"])) / 2
        self.assertAlmostEqual(mid, 100.0)
        limit = float(execution["plan"]["limit_price"])
        # long: ask * (1 + slippage_pct), floored to the tick
        self.assertAlmostEqual(limit, 100.21, places=6)
        # ...so the worst slippage we have permitted ourselves is measurable up front
        self.assertAlmostEqual((limit - mid) / mid, 0.0021, places=6)

    def test_the_limit_band_bounds_the_entry_price(self):
        # `slippage_pct` remains the guard: the IOC limit may not price worse than it.
        exchange, execution, _ = self.run_start(exchange=RecordingExchange(bid="99.99",
                                                                          ask="100.01",
                                                                          last="100"))
        limit = float(execution["plan"]["limit_price"])
        band = self.config["slippage_pct"]
        self.assertLessEqual(limit, 100.01 * (1 + band) + 1e-9)
        self.assertGreaterEqual(limit, 99.99 * (1 - band) - 1e-9)


if __name__ == "__main__":
    unittest.main()
