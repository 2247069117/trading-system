"""The checker must print limits that are exactly the limits the gate enforces.

Historical proposals cannot validate this: replaying them compares an aged snapshot
against a moved regime and a gate that has since gained a rule, so every comparison
shows extra errors and proves nothing. What matters instead is that a Proposer can act
on the printed numbers - so each printed limit is tested at its boundary: a proposal
sitting on the printed limit must pass the corresponding gate check, and one just past
it must fail.

That is the whole point of replacing the hand-mirrored prose: the prompt no longer has
to state the arithmetic at all.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import digest
from proposal_check import limits
from risk_gate import evaluate
from strategy_registry import register
from support import base_config, clear_env, restore_env

SYMBOL = "BTC-USDT-SWAP"
ROOT = Path(__file__).parents[1]
CALIBRATED = {"taker_fee_pct": 0.0005, "expected_slippage_pct": 0.0005,
              "expected_funding_pct": 0.0003}


def regime_record(label="trending", multiplier=1.0):
    """A regime record `gate_view` accepts.

    It must carry `state: assessed`, a fresh `created_at` and a `policy.ttl_seconds`,
    because `gate_view` returns NEUTRAL (multiplier 1.0) for anything else - so a sloppy
    fixture would silently test the no-regime path instead of the multiplier.
    """
    return {"state": "assessed", "label": label, "risk_multiplier": multiplier,
            "disabled_conditions": [], "created_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                                                   time.gmtime()),
            "policy": {"enabled": True, "ttl_seconds": 3600}}


def snapshot(atr=2.0, price=100.0, regime=None, created_at=None):
    """Features under which condition A is genuinely `strong` for a long.

    Keeping the observed strength equal to the declared one stops `signal_overstated`
    from masking the rule under test.
    """
    return {"snapshot_id": "b" * 32, "symbol": SYMBOL, "price": price,
            "created_at": created_at or time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
            "funding": 0.0,
            "features": {"atr": atr, "atr_p95": 10.0 * max(atr, 1.0), "rsi_1h": 35.0,
                         "rsi_4h": 60.0, "macd_dif": 1.0, "macd_dea": 1.0,
                         "high_24h": 110.0, "low_24h": 90.0, "high_7d": 105.0,
                         "low_7d": 88.0, "closed_4h": 100.0, "closed_1h": 100.0,
                         "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0,
                         "upper_wick_ratio": 1.0},
            "regime": regime or regime_record()}


def proposal(stop_distance_pct=2.0, risk_pct=0.001, strength="strong", price=100.0):
    stop = price * (1 - stop_distance_pct / 100.0)
    return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
            "condition": "A", "symbol": SYMBOL, "direction": "long",
            "entry_price": price, "stop_loss": stop, "tp1": price * 1.15,
            "tp2": price * 1.25, "leverage": 1, "risk_pct": risk_pct,
            "signal_strength": strength, "supporting_evidence": ["x"],
            "counter_evidence": ["y"],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}


class LimitsAreTruthfulTests(unittest.TestCase):
    def setUp(self):
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"
        self.config = base_config(**CALIBRATED)

    def gate_errors(self, p, snap):
        return evaluate(p, snap["price"], self.config, snap,
                        regime=self.store_regime(snap))["errors"]

    @staticmethod
    def store_regime(snap):
        return snap.get("regime")

    def test_the_printed_risk_limit_is_what_the_gate_enforces(self):
        snap = snapshot(regime=regime_record("choppy", 0.75))
        lim = limits(proposal(risk_pct=0.001), self.config, snap, snap["regime"])
        at_limit = proposal(risk_pct=lim["risk_limit"])
        self.assertNotIn("risk_budget_exceeded", self.gate_errors(at_limit, snap))
        over = proposal(risk_pct=lim["risk_limit"] * 1.05)
        self.assertIn("risk_budget_exceeded", self.gate_errors(over, snap))

    def test_the_printed_stop_floor_is_what_the_gate_enforces(self):
        # atr deliberately small so the FRICTION floor is the binding one
        snap = snapshot(atr=0.10)
        lim = limits(proposal(), self.config, snap, snap["regime"])
        self.assertGreater(lim["min_stop_distance_pct"], lim["min_stop_distance_atr_pct"])
        just_wide = proposal(stop_distance_pct=lim["min_stop_distance_pct"] * 100 * 1.001)
        self.assertNotIn("sl_too_tight", self.gate_errors(just_wide, snap))
        just_tight = proposal(stop_distance_pct=lim["min_stop_distance_pct"] * 100 * 0.999)
        self.assertIn("sl_too_tight", self.gate_errors(just_tight, snap))

    def test_the_printed_atr_floor_is_what_the_gate_enforces(self):
        # atr deliberately large so the VOLATILITY floor is the binding one
        price = 100.0
        atr = 3.0
        snap = snapshot(atr=atr, price=price)
        lim = limits(proposal(price=price), self.config, snap, snap["regime"])
        self.assertGreater(lim["min_stop_distance_atr"], lim["min_stop_distance_pct"] * price)
        at_floor = proposal(stop_distance_pct=100.0 * atr / price, price=price)
        self.assertNotIn("sl_inside_atr", self.gate_errors(at_floor, snap))
        inside = proposal(stop_distance_pct=100.0 * atr / price * 0.95, price=price)
        self.assertIn("sl_inside_atr", self.gate_errors(inside, snap))

    def test_the_printed_rr_threshold_matches_the_gate(self):
        snap = snapshot(atr=0.10)
        for strength, floor in (("strong", 2.0), ("medium", 2.5)):
            lim = limits(proposal(strength=strength), self.config, snap, snap["regime"])
            self.assertEqual(lim["rr_threshold"], floor)

    def test_the_multiplier_shrinks_the_allowance_not_just_the_position(self):
        # The very confusion that cost 18 proposals: risk_limit must scale WITH the
        # multiplier, so a proposal at the raw strength cap is refused in a muted regime.
        trending_rec = regime_record("trending", 1.0)
        choppy_rec = regime_record("choppy", 0.75)
        trending = limits(proposal(), self.config, snapshot(regime=trending_rec), trending_rec)
        choppy = limits(proposal(), self.config, snapshot(regime=choppy_rec), choppy_rec)
        self.assertLess(choppy["risk_limit"], trending["risk_limit"])
        self.assertAlmostEqual(choppy["risk_limit"], trending["risk_limit"] * 0.75)


class CheckerCliTests(unittest.TestCase):
    """The CLI path the Proposer actually invokes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved = clear_env()
        self.addCleanup(restore_env, self.saved)
        os.environ["TRADING_MODE"] = "demo"

    def test_it_reports_a_missing_snapshot_rather_than_guessing(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(proposal(), handle)
            path = handle.name
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "proposal_check.py"), path],
                              cwd=ROOT, capture_output=True, text=True)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("snapshot" in e for e in report["errors"]), report["errors"])

    def test_unreadable_input_is_reported_as_json(self):
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "proposal_check.py"),
                               "/nonexistent/nope.json"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_a_schema_violation_is_named(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"schema_version": 2}, handle)
            path = handle.name
        proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "proposal_check.py"), path],
                              cwd=ROOT, capture_output=True, text=True)
        report = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("invalid_schema" in e for e in report["errors"]), report["errors"])


if __name__ == "__main__":
    unittest.main()
