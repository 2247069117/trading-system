import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, digest, read_json, utcnow
from strategy_registry import list_strategies
from support import base_config, clear_env, restore_env
import strategist


class StrategistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
        (self.root / "state" / "strategist.json").write_text(json.dumps(
            {"enabled": True, "max_changes": 8, "candidate_ttl_seconds": 604800}))
        self.value = strategist.policy(self.root)
        self.config = base_config()
        self.store = Store(self.root)
        self.store.put("state", "config.json", {})  # unused placeholder, keeps root layout explicit
        self.store.remove("state", "config.json")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def candidate(self, **overrides):
        value = {
            "schema_version": 1, "candidate_id": "a" * 32,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "based_on": {"strategy_id": self.config["strategy_id"],
                         "strategy_version": self.config["strategy_version"],
                         "policy_hash": digest(self.config)},
            "changes": [{"field": "cooldown_seconds", "to": 900,
                         "rationale": "冷却过长导致合格提案被连坐",
                         "expected_effect": "合格提案通过率上升"}],
            "reasoning": "降低冷却窗口",
            "counter_evidence": ["样本量仍然不足"],
        }
        value.update(overrides)
        return value

    def test_policy_is_validated(self):
        self.assertTrue(self.value["enabled"])
        self.assertEqual(self.value["max_changes"], 8)
        (self.root / "state" / "strategist.json").write_text(json.dumps({"max_changes": 0}))
        with self.assertRaisesRegex(ValueError, "max_changes"):
            strategist.policy(self.root)

    def test_risk_ceilings_are_not_tunable(self):
        for field in ("max_risk_pct", "max_leverage", "max_margin_pct",
                      "max_notional_pct", "daily_drawdown_pct"):
            self.assertNotIn(field, strategist.TUNABLE)
            self.assertIn(field, strategist.FORBIDDEN)

    def test_apply_candidate_rejects_forbidden_and_out_of_range(self):
        with self.assertRaisesRegex(ValueError, "not tunable"):
            strategist.apply_candidate(self.config, {"changes": [
                {"field": "max_risk_pct", "to": 0.05}]})
        with self.assertRaisesRegex(ValueError, "outside"):
            strategist.apply_candidate(self.config, {"changes": [
                {"field": "cooldown_seconds", "to": 10 ** 9}]})
        with self.assertRaisesRegex(ValueError, "boolean"):
            strategist.apply_candidate(self.config, {"changes": [
                {"field": "allow_weak_signals", "to": 5}]})

    def test_apply_candidate_builds_a_valid_full_config(self):
        derived = strategist.apply_candidate(
            self.config, {"changes": [{"field": "close_at_hours", "to": 72}],
                          "symbols_remove": ["ETH-USDT-SWAP"]}, version="challenger-9")
        self.assertEqual(derived["close_at_hours"], 72)
        self.assertNotIn("ETH-USDT-SWAP", derived["symbols"])
        self.assertEqual(derived["strategy_version"], "challenger-9")
        self.assertNotEqual(digest(derived), digest(self.config))

    def test_ingest_accepts_and_reports_the_diff(self):
        record = strategist.ingest(self.store, self.config, self.value, self.candidate())
        self.assertEqual(record["state"], "accepted")
        self.assertEqual(record["diff"], [{"field": "cooldown_seconds", "from": 1800, "to": 900}])
        self.assertEqual(len(self.store.events("candidate")), 1)

    def test_ingest_rejects_a_stale_policy_basis(self):
        stale = self.candidate(based_on={"strategy_id": "baseline", "strategy_version": "old",
                                         "policy_hash": "b" * 64})
        record = strategist.ingest(self.store, self.config, self.value, stale)
        self.assertEqual(record["state"], "rejected")
        self.assertEqual(record["rejection"], "stale_policy_basis")

    def test_ingest_rejects_too_many_changes(self):
        changes = [{"field": "cooldown_seconds", "to": 900 + index, "rationale": "x",
                    "expected_effect": "y"} for index in range(9)]
        record = strategist.ingest(self.store, self.config, self.value,
                                   self.candidate(changes=changes))
        self.assertEqual(record["rejection"], "too_many_changes")

    def test_ingest_rejects_malformed_output_without_crashing(self):
        record = strategist.ingest(self.store, self.config, self.value,
                                   {"schema_version": 1, "surprise": True})
        self.assertEqual(record["state"], "rejected")
        self.assertIn("invalid_schema", record["rejection"])
        self.assertIsNotNone(self.store.get("candidate", record["candidate_id"]))

    def test_ingest_is_idempotent_and_archives_the_file(self):
        path = self.root / "candidates" / "strategy-a.json"
        path.parent.mkdir()
        path.write_text(json.dumps(self.candidate()))
        first = strategist.ingest(self.store, self.config, self.value, self.candidate(),
                                   source="strategy-a.json", source_path=str(path))
        self.assertEqual(first["state"], "accepted")
        self.assertIn("archive/inbox/", first["archived"])
        self.assertFalse(path.exists())
        second = strategist.ingest(self.store, self.config, self.value, self.candidate())
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self.store.all("candidate")), 1)

    def test_wake_runs_once_per_utc_day_and_force_bypasses(self):
        first = strategist.wake(self.store, self.config, self.value)
        second = strategist.wake(self.store, self.config, self.value)
        forced = strategist.wake(self.store, self.config, self.value, force=True)
        self.assertTrue(first["wake"])
        self.assertIn("thresholds", first["context"])
        self.assertIn("tunable", first["context"])
        self.assertFalse(second["wake"])
        self.assertTrue(forced["wake"])

    def test_wake_is_silent_when_disabled(self):
        result = strategist.wake(self.store, self.config, {**self.value, "enabled": False})
        self.assertFalse(result["wake"])
        self.assertIsNone(result["context"])

    def test_review_never_writes_the_live_config(self):
        record = strategist.ingest(self.store, self.config, self.value, self.candidate())
        result = strategist.review(self.store, self.config, record["candidate_id"])
        self.assertEqual(result["diff"][0]["to"], 900)
        self.assertFalse((self.root / "state" / "config.json").exists())
        self.assertIn("never written", result["note"])

    def test_stage_registers_a_shadow_version(self):
        record = strategist.ingest(self.store, self.config, self.value, self.candidate())
        with self.assertRaisesRegex(ValueError, "stage the candidate first"):
            strategist.replay_candidate(self.store, self.config, record["candidate_id"])
        staged = strategist.stage(self.store, self.config, record["candidate_id"], "challenger-9")
        # Staging binds the challenger version into the configuration, so the
        # staged policy hash differs from the version-less candidate hash.
        self.assertEqual(staged["policy_hash"], digest(read_json(staged["config_path"])))
        versions = {row["version"]: row for row in list_strategies(self.store)}
        self.assertEqual(versions["challenger-9"]["status"], "shadow")
        self.assertTrue(Path(staged["config_path"]).exists())
        self.assertEqual(read_json(staged["config_path"])["cooldown_seconds"], 900)

    def test_staged_candidate_replays_offline(self):
        record = strategist.ingest(self.store, self.config, self.value, self.candidate())
        strategist.stage(self.store, self.config, record["candidate_id"], "challenger-9")
        result = strategist.replay_candidate(self.store, self.config, record["candidate_id"])
        self.assertEqual(result["version"], "challenger-9")
        self.assertEqual(result["shadow_results"], 0)
        self.assertFalse(result["report"]["eligible"])

    def test_staged_candidate_replays_offline(self):
        record = strategist.ingest(self.store, self.config, self.value, self.candidate())
        strategist.stage(self.store, self.config, record["candidate_id"], "challenger-9")
        result = strategist.replay_candidate(self.store, self.config, record["candidate_id"])
        self.assertEqual(result["version"], "challenger-9")
        self.assertEqual(result["shadow_results"], 0)
        self.assertFalse(result["report"]["eligible"])

    def test_stage_rejects_an_unaccepted_candidate(self):
        stale = self.candidate(based_on={"strategy_id": "baseline", "strategy_version": "old",
                                         "policy_hash": "b" * 64})
        record = strategist.ingest(self.store, self.config, self.value, stale)
        with self.assertRaisesRegex(ValueError, "not accepted"):
            strategist.stage(self.store, self.config, record["candidate_id"], "challenger-9")

    def test_context_exposes_tunable_ranges_and_analytics(self):
        context = strategist.context(self.store, self.config)
        self.assertEqual(context["strategy"]["policy_hash"], digest(self.config))
        self.assertEqual(context["thresholds"]["cooldown_seconds"], 1800)
        self.assertEqual(context["tunable"]["close_at_hours"], {"kind": "int", "min": 2, "max": 168})
        self.assertIn("analytics", context)
        self.assertIn("max_risk_pct", context["forbidden_fields"])


if __name__ == "__main__":
    unittest.main()
