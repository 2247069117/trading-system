"""A `disabled_conditions` proposal must be VERIFIABLE, or the lever is fake.

`rr_min_*` became a dead key: after the geometry was unified every candidate scored
net R:R 2.6364, so thresholds from 0.5 to 2.5 all passed and a proposal moved nothing.
The same trap waited for `disabled_conditions` - the bar lived in `state/regime.json`,
outside `policy_hash`, and `replay` never applied it. Two candidates differing only in
which template they bar would have produced BYTE-IDENTICAL evidence, and the promotion
gate would have been comparing a candidate against itself.

These tests pin the property that makes the lever real: barring a template changes the
evidence, by removing exactly that template's trades.

The snapshot fixture is built from `market.signal`'s own conditions rather than copied from
the live store: a hand-built feature dict with the wrong keys simply fires no template, and
a test that asserts nothing about an empty run passes for the wrong reason - which is why
`test_the_fixture_actually_produces_candidates` exists.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, digest                       # noqa: E402
from regime import validate_conditions                 # noqa: E402
from replay import _gate_at, replay                    # noqa: E402
from strategy_registry import register, strategy_identity  # noqa: E402

SYMBOL = "BTC-USDT-SWAP"
START = datetime(2026, 9, 18, 0, 0, tzinfo=timezone.utc)


def _features(**overrides):
    """Features that fire templates A (medium) and B (strong), long, and nothing else.

    Read off `market.signal`: A-long wants a 2% drawdown from the 24h high, RSI(1h) < 40, a
    long lower wick and a positive MACD; B-long wants a 4h close above the 7d high, volume
    >= 1.5x and RSI(4h) in 50..70. The MACD pair is deliberately negative, which is exactly
    what keeps A at `medium` (3 of 4 checks) instead of `strong`.
    """
    value = {"atr": 1.5, "atr_p95": 2.0, "rsi_1h": 35.0, "rsi_4h": 60.0,
             "macd_dif": -1.0, "macd_dea": -1.0,
             "high_24h": 100.0, "low_24h": 95.0, "high_7d": 100.0, "low_7d": 90.0,
             "closed_4h": 105.0, "closed_1h": 97.5,
             "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0, "upper_wick_ratio": 0.1}
    value.update(overrides)
    return value


def _snapshot(index, price=97.5):
    at = (START + timedelta(minutes=15 * index)).isoformat()
    return {"snapshot_id": digest(["fixture", index])[:32], "created_at": at,
            "symbol": SYMBOL, "price": price, "funding": 0.00001,
            "features": _features(), "candles_1h": [], "candles_4h": [], "ticker": {}}


class GateAtTests(unittest.TestCase):
    """`_gate_at` must agree with the live gate, including when it has no opinion."""

    def setUp(self):
        # `created_at` at 00:00 with the default 3600s TTL.
        self.record = {"created_at": "2026-09-18T00:00:00+00:00", "state": "assessed",
                       "label": "choppy", "risk_multiplier": 0.75,
                       "disabled_conditions": ["B"],
                       "policy": {"enabled": True, "ttl_seconds": 3600}}
        self.stamp = 1789689600.0    # 2026-09-18T00:00:00Z
        self.fresh = self.stamp + 1800
        self.stale = self.stamp + 28800

    def test_a_stale_reading_bars_nothing_like_the_live_gate(self):
        # `gate_view` degrades a stale record to NEUTRAL, so the live gate refuses nothing.
        # A rig that kept applying the old label would score trades the live system takes.
        skip, barred = _gate_at([(self.stamp, self.record)], self.stale, {"choppy": ["B"]})
        self.assertFalse(skip)
        self.assertEqual(barred, [])

    def test_a_fresh_reading_applies_the_candidates_own_bar(self):
        skip, barred = _gate_at([(self.stamp, self.record)], self.fresh, {"choppy": ["B"]})
        self.assertFalse(skip)
        self.assertEqual(barred, ["B"])

    def test_the_bar_comes_from_the_candidate_not_the_record(self):
        """Otherwise a proposal to bar a template changes nothing about its evidence."""
        skip, barred = _gate_at([(self.stamp, self.record)], self.fresh,
                                {"choppy": ["A", "B", "C"]})
        self.assertEqual(sorted(barred), ["A", "B", "C"])

    def test_no_records_at_all_means_ungated_rather_than_skipped(self):
        """A deployment with no regime history must still produce evidence."""
        skip, barred = _gate_at([], self.fresh, {"choppy": ["B"]})
        self.assertFalse(skip)
        self.assertEqual(barred, [])

    def test_a_snapshot_before_the_first_record_is_skipped(self):
        skip, _ = _gate_at([(self.stamp, self.record)], self.stamp - 600, {"choppy": ["B"]})
        self.assertTrue(skip)


class ProposalIsVerifiableTests(unittest.TestCase):
    """End to end: two policies differing only in the bar must not score the same."""

    SNAPSHOTS = 30
    HORIZON = 4

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="evidence-"))
        self.store = Store(self.root)
        self.base = json.loads((ROOT / "state" / "config.json").read_text(encoding="utf-8"))
        self.base["strategy_version"] = "evidence-test"
        self.base["symbols"] = [SYMBOL]
        for index in range(self.SNAPSHOTS):
            item = _snapshot(index)
            self.store.put("snapshot", item["snapshot_id"], item, immutable=True)
        # A fresh record covering the whole fixture window, so the gate applies a bar
        # instead of degrading to neutral.
        self.store.event("regime", {"schema_version": 1, "state": "assessed",
                                    "created_at": START.isoformat(), "label": "choppy",
                                    "risk_multiplier": 0.75, "disabled_conditions": ["B"],
                                    "policy": {"enabled": True, "ttl_seconds": 86400}})

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _policy(self, version, barred):
        value = dict(self.base, strategy_version=version,
                     disabled_conditions={"trending": [], "choppy": barred,
                                          "high_volatility": []})
        register(self.store, value["strategy_id"], version, "a" * 64,
                 value["feature_version"], digest(value), "shadow")
        return value

    def _replay(self, version, barred):
        return replay(self.store, "baseline", version, horizon=self.HORIZON,
                      config=self._policy(version, barred))

    def test_the_fixture_actually_produces_candidates(self):
        """Guard: a fixture that fires no template would make every other test vacuous."""
        results = self._replay("evidence-guard", [])
        self.assertGreater(len(results), 0, "fixture produced no candidates at all")
        self.assertEqual({item["condition"] for item in results}, {"A", "B"})

    def test_barring_a_template_removes_exactly_that_templates_trades(self):
        first = self._replay("evidence-open", [])
        second = self._replay("evidence-barred", ["B"])
        self.assertTrue(first, "fixture produced no candidates at all")
        self.assertLess(len(second), len(first),
                        "barring a template must produce FEWER records, or the bar is inert")
        keys = lambda rows: {(item["snapshot_id"], item["direction"], item["condition"])   # noqa: E731
                             for item in rows}
        self.assertEqual(keys(second), {key for key in keys(first) if key[2] != "B"},
                         "the bar must remove the barred template and nothing else")

    def test_barring_every_template_leaves_nothing_to_score(self):
        """The `rr_min` failure mode, pinned: identical evidence = unverifiable change."""
        first = self._replay("evidence-open2", [])
        second = self._replay("evidence-barred2", ["A", "B", "C"])
        self.assertGreater(len(first), 0)
        self.assertEqual(second, [], "barring every template must leave nothing to score")

    def test_the_two_policies_are_distinguishable_by_hash(self):
        """The bar must be inside the identity, or two candidates' evidence pools.

        It used to sit in `state/regime.json`, outside `policy_hash`: a candidate barring B
        hashed exactly like the incumbent, so `score()` would have averaged them together.
        """
        open_policy = self._policy("evidence-hash-open", [])
        barred_policy = self._policy("evidence-hash-barred", ["B"])
        self.assertNotEqual(digest(open_policy), digest(barred_policy))
        first = strategy_identity(self.store.get("strategy", "baseline:evidence-hash-open"))
        second = strategy_identity(self.store.get("strategy", "baseline:evidence-hash-barred"))
        self.assertNotEqual(first, second)


class PrecedenceTests(unittest.TestCase):
    """`state/config.json` owns the bar; `state/regime.json` is only the fallback.

    This is the one thing an operator can get wrong, because both files can carry the key
    and only one of them is inside `policy_hash`. Editing the regime file while the config
    carries the key would change nothing and look like a bug.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="precedence-"))
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_regime(self, value):
        (self.root / "state" / "regime.json").write_text(json.dumps(value), encoding="utf-8")

    def test_the_config_wins_over_the_regime_file(self):
        from regime import policy
        self._write_regime({"disabled_conditions": {"trending": ["A"], "choppy": ["A"],
                                                    "high_volatility": ["A"]}})
        config = {"disabled_conditions": {"trending": [], "choppy": ["B"],
                                          "high_volatility": []}}
        self.assertEqual(policy(config, self.root)["disabled_conditions"]["choppy"], ["B"])
        self.assertEqual(policy(config, self.root)["disabled_conditions"]["trending"], [])

    def test_the_regime_file_still_works_when_the_config_is_silent(self):
        """An older config (and every pre-baseline-18 rollback target) has no such key."""
        from regime import policy
        self._write_regime({"disabled_conditions": {"trending": [], "choppy": ["B"],
                                                    "high_volatility": []}})
        self.assertEqual(policy({}, self.root)["disabled_conditions"]["choppy"], ["B"])


class ValidatorTests(unittest.TestCase):
    """The bar a proposal must clear is the gate's own validator, not a second copy."""

    def test_a_complete_object_is_accepted(self):
        value = {"trending": [], "choppy": ["B"], "high_volatility": []}
        self.assertIs(validate_conditions(value), value)

    def test_a_partial_object_is_refused_because_it_would_clear_a_regime(self):
        with self.assertRaisesRegex(ValueError, "must state every regime label"):
            validate_conditions({"choppy": ["B"]})

    def test_an_unknown_template_is_refused(self):
        with self.assertRaisesRegex(ValueError, "subset of"):
            validate_conditions({"trending": ["D"], "choppy": [], "high_volatility": []})

    def test_a_repeated_template_is_refused(self):
        with self.assertRaisesRegex(ValueError, "repeats"):
            validate_conditions({"trending": [], "choppy": ["B", "B"], "high_volatility": []})

    def test_a_non_object_is_refused(self):
        with self.assertRaisesRegex(ValueError, "must be an object"):
            validate_conditions(["B"])


if __name__ == "__main__":
    unittest.main()
