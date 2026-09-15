import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, utcnow
from support import clear_env, restore_env
from regime import DEFAULT_POLICY, assess, classify, gate_view, policy
from risk_gate import evaluate, size_order
from supervisor import Supervisor


def bars(series, now):
    """Confirmed 1h candles ending at the last completed hour."""
    rows = []
    end = int(now // 3600) * 3600 - 3600
    for index, (close, half_range) in enumerate(series):
        stamp = end - (len(series) - 1 - index) * 3600
        rows.append([str(stamp * 1000), str(round(close - half_range / 2, 6)),
                     str(round(close + half_range, 6)), str(round(close - half_range, 6)),
                     str(round(close, 6)), "100", "0", "0", "1"])
    return rows


def series(kind):
    wild = [(100 + (5 if index % 2 else -5), 5) for index in range(20)]
    if kind == "choppy":
        return wild + [(100 + (0.1 if index % 2 else -0.1), 0.1) for index in range(30)]
    if kind == "trending":
        return wild + [(100 + 0.35 * index, 0.25) for index in range(30)]
    return wild + [(100 + (6 if index % 2 else -6), 6) for index in range(30)]


class RegimeGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        self.now = time.time()
        self.config = {
            "version": 2, "mode": "demo", "symbols": ["BTC-USDT-SWAP"],
            "max_leverage": 3, "max_risk_pct": .005, "max_entry_deviation_pct": .005,
            "taker_fee_pct": .0005, "expected_slippage_pct": .0005, "expected_funding_pct": .0003, "slippage_pct": .002,
            "max_notional_pct": .6, "max_margin_pct": .3, "max_spread_pct": .001,
            "allow_weak_signals": False,
            "proposal_ttl_seconds": 900, "snapshot_ttl_seconds": 300,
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

    def record(self, label, multiplier, disabled=(), age=0.0):
        created = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
        return {"schema_version": 1, "created_at": created, "state": "assessed",
                "label": label, "risk_multiplier": multiplier,
                "disabled_conditions": list(disabled), "metrics": {}, "errors": [],
                "policy": {**DEFAULT_POLICY, "ttl_seconds": 3600}}

    def test_tracked_regime_policy_is_valid(self):
        # Structure only: the operator may tune thresholds in the tracked file.
        value = policy(root=Path(__file__).parents[1])
        self.assertIsInstance(value["enabled"], bool)
        for label in ("trending", "choppy", "high_volatility"):
            self.assertTrue(0 < value["risk_multiplier"][label] <= 1)
            self.assertTrue(set(value["disabled_conditions"][label]) <= {"A", "B", "C"})
        for key in ("atr_rank_high", "funding_extreme_pct", "trend_slope_pct"):
            self.assertTrue(0 < value[key] <= 1)
        self.assertTrue(value["reference_symbols"])
        self.assertTrue(60 <= value["ttl_seconds"] <= 86400)

    def test_classify_labels(self):
        current_policy = {**DEFAULT_POLICY}
        labels = {kind: classify(bars(series(kind), self.now), 0.0, current_policy, self.now)["label"]
                  for kind in ("choppy", "trending", "high_volatility")}
        self.assertEqual(labels, {"choppy": "choppy", "trending": "trending",
                                  "high_volatility": "high_volatility"})

    def test_funding_extreme_forces_high_volatility(self):
        result = classify(bars(series("choppy"), self.now), 0.002, {**DEFAULT_POLICY}, self.now)
        self.assertEqual(result["label"], "high_volatility")

    def test_gate_view_is_neutral_when_missing_stale_or_unavailable(self):
        self.assertEqual(gate_view(None)["risk_multiplier"], 1.0)
        stale = gate_view(self.record("choppy", 0.75, ["B"], age=7200))
        self.assertEqual(stale["state"], "stale")
        self.assertEqual(stale["risk_multiplier"], 1.0)
        self.assertEqual(stale["disabled_conditions"], [])
        unavailable = gate_view({"state": "unavailable", "created_at": utcnow()})
        self.assertFalse(unavailable["fresh"])
        fresh = gate_view(self.record("choppy", 0.75, ["B"]))
        self.assertTrue(fresh["fresh"])
        self.assertEqual(fresh["risk_multiplier"], 0.75)

    def test_risk_gate_applies_multiplier_and_disabled_condition(self):
        proposal = {**self.proposal, "risk_pct": .003, "condition": "A"}
        result = evaluate(proposal, current_price=100.0, config=self.config,
                          regime=self.record("high_volatility", 0.5, ["A"]))
        self.assertIn("condition_disabled_by_regime", result["errors"])
        self.assertIn("risk_budget_exceeded", result["errors"])
        self.assertEqual(result["regime"]["risk_multiplier"], 0.5)
        # Without a regime record the configured ceiling is unchanged.
        plain = evaluate(proposal, current_price=100.0, config=self.config)
        self.assertEqual(plain["errors"], [])
        self.assertEqual(plain["regime"]["risk_multiplier"], 1.0)

    def test_size_order_scales_budget_by_regime_multiplier(self):
        ticker = {"ts": str(int(time.time() * 1000)), "bidPx": "99.99",
                  "askPx": "100.01", "last": "100"}
        instrument = {"instId": "BTC-USDT-SWAP", "state": "live", "ctType": "linear",
                      "settleCcy": "USDT", "ctValCcy": "BTC", "ctVal": "0.01",
                      "ctMult": "1", "minSz": "1", "lotSz": "1", "tickSz": "0.01"}
        account = {"equity": 100000, "available": 100000}
        full = size_order(self.proposal, ticker, instrument, account, self.config)
        half = size_order(self.proposal, ticker, instrument, account, self.config,
                          regime=self.record("high_volatility", 0.5))
        self.assertLess(int(half["quantity"]), int(full["quantity"]))
        self.assertAlmostEqual(int(half["quantity"]) * 2, int(full["quantity"]), delta=2)

    def test_size_order_rejects_condition_disabled_by_regime(self):
        ticker = {"ts": str(int(time.time() * 1000)), "bidPx": "99.99",
                  "askPx": "100.01", "last": "100"}
        instrument = {"instId": "BTC-USDT-SWAP", "state": "live", "ctType": "linear",
                      "settleCcy": "USDT", "ctValCcy": "BTC", "ctVal": "0.01",
                      "ctMult": "1", "minSz": "1", "lotSz": "1", "tickSz": "0.01"}
        account = {"equity": 100000, "available": 100000}
        with self.assertRaisesRegex(ValueError, "condition_disabled_by_regime"):
            size_order({**self.proposal, "condition": "B"}, ticker, instrument, account,
                       self.config, regime=self.record("choppy", 0.75, ["B"]))

    def test_current_regime_seals_the_assessment(self):
        class Exchange:
            def candles(self, symbol, bar, count):
                return bars(series("choppy"), time.time())

            def funding(self, symbol):
                return {"fundingRate": "0.0"}

        store = Store(self.root)
        supervisor = object.__new__(Supervisor)
        supervisor.store = store
        # Pin the built-in policy so a locally tuned state/regime.json cannot
        # change this test's expectation.
        supervisor.config = {**self.config, "regime": {**DEFAULT_POLICY}}
        supervisor.exchange = Exchange()
        record = supervisor.current_regime()
        self.assertEqual(record["state"], "assessed")
        self.assertEqual(record["label"], "choppy")
        self.assertEqual(record["disabled_conditions"], DEFAULT_POLICY["disabled_conditions"]["choppy"])
        self.assertEqual(store.get("regime", "latest"), record)
        self.assertEqual(len(store.events("regime")), 1)
        store.close()

    def test_current_regime_degrades_to_neutral_on_data_failure(self):
        class Exchange:
            def candles(self, symbol, bar, count):
                raise ValueError("stale candles")

            def funding(self, symbol):
                return {"fundingRate": "0.0"}

        store = Store(self.root)
        supervisor = object.__new__(Supervisor)
        supervisor.store = store
        supervisor.config = self.config
        supervisor.exchange = Exchange()
        record = supervisor.current_regime()
        self.assertEqual(record["state"], "unavailable")
        self.assertEqual(record["risk_multiplier"], 1.0)
        self.assertEqual(record["disabled_conditions"], [])
        self.assertEqual(gate_view(record)["risk_multiplier"], 1.0)
        store.close()


if __name__ == "__main__":
    unittest.main()
