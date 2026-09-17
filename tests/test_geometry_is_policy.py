#!/usr/bin/env python3
"""Route B: the traded geometry must be the policy's, on both sides.

Before this, the exit geometry was policy but read ONLY by the replay rig:
`replay._candidate` derived stop/TP1/TP2 from `stop_atr_mult`/`tp1_r_mult`/`tp2_r_mult`
while the executor placed `proposal["stop_loss"]/["tp1"]/["tp2"]` verbatim — whatever the
proposer wrote. The two had drifted far apart (settled trades ran tp1_r 2.70-6.52 against
a 2.5 policy default), so a candidate could move the RIG and not the strategy. The
reviewer rejected baseline-14 on exactly that ground: "只改了模拟器常量".

Three properties have to hold together, and each one alone is insufficient:

  1. the gate REFUSES any geometry other than the derived one (`geometry_off_policy`),
     which is what makes the policy binding on live trading at all;
  2. the rig and the gate derive from the SAME function, or the evidence describes a
     system nobody trades;
  3. `validate_config` refuses a policy whose own geometry cannot clear its own entry
     standard — the self-lock, where `net_rr` is strictly below the gross multiple so
     `tp1_r_mult <= rr_min` admits nothing, forever.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from common import derived_levels, net_rr, round_trip_cost_fraction  # noqa: E402
from risk_gate import evaluate, rr_threshold  # noqa: E402
from support import base_config  # noqa: E402

SYMBOL = "BTC-USDT-SWAP"
ENTRY, ATR = 100.0, 2.0


def snapshot(atr=ATR):
    return {"snapshot_id": "b" * 32, "symbol": SYMBOL, "price": ENTRY,
            "created_at": "2026-09-17T06:00:00+00:00", "funding": 0.0,
            "features": {"atr": atr, "atr_p95": 10.0, "rsi_1h": 35.0, "rsi_4h": 60.0,
                         "macd_dif": 1.0, "macd_dea": 1.0, "high_24h": 110.0,
                         "low_24h": 90.0, "high_7d": 105.0, "low_7d": 88.0,
                         "closed_4h": 100.0, "closed_1h": 100.0, "volume_4h_ratio": 2.0,
                         "lower_wick_ratio": 2.0, "upper_wick_ratio": 1.0}}


def proposal(config, stop, tp1, tp2, **overrides):
    value = {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
             "created_at": "2026-09-17T06:00:00+00:00", "symbol": SYMBOL,
             "direction": "long", "condition": "A", "signal_strength": "medium",
             "entry_price": ENTRY, "stop_loss": stop, "tp1": tp1, "tp2": tp2,
             "leverage": 1, "risk_pct": 0.001, "supporting_evidence": ["x"],
             "counter_evidence": ["y"]}
    value.update(overrides)
    return value


class GateEnforcesPolicyGeometry(unittest.TestCase):
    def setUp(self):
        # A policy whose ATR stop binds, so the geometry check is tested rather than the
        # friction floor: atr 2.0 on an entry of 100 gives a 3.0 stop against a 1.8 floor.
        self.config = base_config(max_spread_pct=.002)
        self.config.update({"stop_atr_mult": 1.5, "tp1_r_mult": 3.0, "tp2_r_mult": 3.5})
        self.levels = derived_levels(ENTRY, ATR, "long", self.config)

    def gate(self, p):
        order = {k: p[k] for k in ("entry_price", "stop_loss", "tp1", "tp2", "direction",
                                   "signal_strength")}
        proposal_obj = dict(p)
        proposal_obj.update(order)
        return evaluate(proposal_obj, ENTRY, self.config, snapshot=snapshot())

    def test_the_derived_levels_are_accepted(self):
        r = self.gate(proposal(self.config, self.levels["stop_loss"],
                               self.levels["tp1"], self.levels["tp2"]))
        self.assertNotIn("geometry_off_policy", r["errors"])
        self.assertGreaterEqual(r["calculated_rr"], rr_threshold(self.config, "medium"))

    def test_a_wider_homemade_target_is_refused(self):
        """The 6.5R shape live trading actually used must now be impossible."""
        r = self.gate(proposal(self.config, self.levels["stop_loss"],
                               ENTRY + self.levels["risk"] * 6.5,
                               ENTRY + self.levels["risk"] * 9.0))
        self.assertIn("geometry_off_policy", r["errors"])

    def test_the_old_policy_default_target_is_refused(self):
        r = self.gate(proposal(self.config, self.levels["stop_loss"],
                               ENTRY + self.levels["risk"] * 2.5,
                               ENTRY + self.levels["risk"] * 3.5))
        self.assertIn("geometry_off_policy", r["errors"])

    def test_a_tightened_stop_is_refused(self):
        """Widening R:R by moving the stop up is the other half of the same bypass."""
        r = self.gate(proposal(self.config, self.levels["stop_loss"] + self.levels["risk"] * 0.2,
                               self.levels["tp1"], self.levels["tp2"]))
        self.assertIn("geometry_off_policy", r["errors"])

    def test_tick_rounding_is_tolerated(self):
        """A level rounded to a coarse tickSz is still policy geometry."""
        tol = 0.02 * self.levels["risk"]
        r = self.gate(proposal(self.config, self.levels["stop_loss"] + tol * 0.5,
                               self.levels["tp1"] - tol * 0.5, self.levels["tp2"]))
        self.assertNotIn("geometry_off_policy", r["errors"])


class RigAndGateShareOneFunction(unittest.TestCase):
    def test_the_rig_builds_candidates_from_the_shared_derivation(self):
        """Property 2: one function, or the evidence describes a system nobody trades."""
        source = (ROOT / "scripts" / "replay.py").read_text(encoding="utf-8")
        self.assertIn("derived_levels(", source,
                      "the rig must derive through common.derived_levels")
        self.assertNotIn("atr * geo[", source,
                         "the rig must not compute the stop itself any more")

    def test_the_gate_checks_against_the_shared_derivation(self):
        source = (ROOT / "scripts" / "risk_gate.py").read_text(encoding="utf-8")
        self.assertIn("derived_levels(", source)
        self.assertIn("geometry_off_policy", source)

    def test_the_friction_floor_is_the_binding_stop_on_low_volatility(self):
        """The conflict this route had to resolve: a pure ATR stop is refused on BTC.

        Measured live: 1.5*ATR gives BTC 0.56% and ETH 1.53% against a 1.80% floor, so a
        geometry-only stop would be vetoed by the gate's own `sl_too_tight` on both.
        Taking the maximum is what keeps the rule satisfiable instead of contradictory.
        """
        config = base_config(max_spread_pct=.002)
        config.update({"stop_atr_mult": 1.5, "tp1_r_mult": 3.0, "tp2_r_mult": 3.5})
        floor = round_trip_cost_fraction(config) / config["max_friction_r"]
        # BTC-like: ATR is 0.37% of price, so the ATR stop is far below the friction floor
        btc = derived_levels(79661.1, 418.37, "long", config)
        self.assertAlmostEqual(btc["risk"] / 79661.1, floor, places=9)
        # SOL-like: ATR is 1.45%, so the ATR stop binds
        sol = derived_levels(100.0, 1.45, "long", config)
        self.assertAlmostEqual(sol["risk"], 1.5 * 1.45, places=9)
        self.assertGreater(sol["risk"] / 100.0, floor)


class PolicyCannotSelfLock(unittest.TestCase):
    """Property 3: a policy whose geometry cannot clear its own standard is invalid."""

    def test_net_rr_is_strictly_below_the_gross_multiple(self):
        config = base_config(max_spread_pct=.002)
        floor = round_trip_cost_fraction(config) / config["max_friction_r"]
        for stop in (1.8, 3.0, 10.0, 50.0):
            self.assertLess(net_rr(2.5, stop / 100, config), 2.5,
                            "net R:R must be below the gross multiple at %s%%" % stop)

    def test_equal_target_and_standard_admits_nothing(self):
        """The reviewer's measured case: tp1_r_mult 1.5 against rr_min 2.5."""
        config = base_config(max_spread_pct=.002)
        floor = round_trip_cost_fraction(config) / config["max_friction_r"]
        for stop in (0.018, 0.03, 0.10, 0.50):
            self.assertLess(net_rr(1.5, stop, config), 2.5)

    def test_the_committed_policy_passes_its_own_standard(self):
        """The live config must not be self-locking - this is the check that caught it."""
        import json
        live = json.loads((ROOT / "state" / "config.json").read_text())
        floor = round_trip_cost_fraction(live) / live["max_friction_r"]
        worst = net_rr(live.get("tp1_r_mult", 2.5), floor, live)
        self.assertGreaterEqual(worst, rr_threshold(live, "medium"),
                                "state/config.json would refuse every proposal")


if __name__ == "__main__":
    unittest.main()