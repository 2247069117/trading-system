"""A candidate that can never produce evidence must be DIAGNOSED, not reported as progress.

`prepare()` used to treat any completed replay as a minted result, so a candidate whose own
entry standard admitted no snapshot printed `已生成回放证据：0 → 0 条` every tick, forever.
That is the failure shape this project keeps finding: each component exits 0, the loop looks
healthy, and nothing is ever promoted. `baseline-14` did it sixteen times.

These tests pin the behaviour that makes the stall visible and bounded:

  * a zero-mint replay is reported under `stalled`, never under `prepared`;
  * a candidate whose config is permanently invalid (the self-lock) is diagnosed with the
    reason `validate_config` gives, and recorded so it is not re-replayed;
  * a transient zero-mint (valid config, no snapshots yet) is NOT recorded, because it can
    clear itself;
  * a refusal from `replay_candidate` itself is contained to that candidate rather than
    failing the whole tick;
  * the replay budget counts replays actually spent, so diagnostics cost nothing.
"""
import json
import pathlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import autopromote                      # noqa: E402

LIVE_CONFIG = json.loads((ROOT / "state" / "config.json").read_text(encoding="utf-8"))
from common import Store, digest        # noqa: E402
from strategy_registry import register, strategy_key  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.store = Store(self.root)
        self.config = json.loads(json.dumps(LIVE_CONFIG))
        self.config.update({"strategy_version": "baseline-2",
                            "challenger_min_samples": 2,
                            "challenger_min_profit_factor": 1.2,
                            "challenger_max_drawdown_ratio": 0.50})
        live = Path(self.root) / "state" / "config.json"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps(self.config), encoding="utf-8")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def add_version(self, version, status="shadow"):
        return register(self.store, "baseline", version, "a" * 64, "market-2",
                        digest({"v": version}), status)

    def stage(self, version, candidate_id=None, config=None):
        candidate = candidate_id or (version + "-cid").ljust(32, "0")
        derived = dict(config or self.config, strategy_version=version)
        path = (pathlib.Path(self.root) / "state" / "analytics" / "candidates"
                / (candidate + "-config.json"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(derived), encoding="utf-8")
        self.store.put("candidate_stage", candidate,
                       {"candidate_id": candidate, "version": version,
                        "config_path": str(path), "policy_hash": "h" * 64,
                        "at": "2026-09-17T00:00:00+00:00"})
        return candidate

    def fake_replay(self, shadow_results):
        def fake(store, config, candidate_id, horizon=None):
            return {"shadow_results": shadow_results, "report": {"eligible": False}}
        return fake


class ZeroMintIsAStallTests(Base):
    def test_a_zero_mint_replay_is_reported_as_stalled_not_prepared(self):
        self.add_version("baseline-2")
        self.stage("baseline-2")
        original = autopromote.replay_candidate
        autopromote.replay_candidate = self.fake_replay(0)
        try:
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(result["prepared"], [],
                         "0 evidence is not progress and must never be reported as such")
        self.assertEqual(len(result["stalled"]), 1)
        self.assertEqual(result["stalled"][0]["shadow_results"], 0)

    def test_the_stall_names_the_self_lock_when_the_config_is_invalid(self):
        """The baseline-14 case: tp1_r_mult at rr_min, so the gate refuses every snapshot."""
        locked = dict(self.config, strategy_version="baseline-2",
                      tp1_r_mult=1.5, rr_min_strong=1.5, rr_min_medium=1.5)
        self.add_version("baseline-2")
        self.stage("baseline-2", config=locked)
        original = autopromote.replay_candidate
        autopromote.replay_candidate = self.fake_replay(0)
        try:
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        row = result["stalled"][0]
        self.assertTrue(row["permanent"], "an invalid config can never become valid")
        self.assertIn("self-locking", row["reason"],
                      "the diagnosis must name the actual cause, got: %r" % row["reason"])

    def test_a_permanent_stall_is_recorded_and_not_replayed_again(self):
        locked = dict(self.config, strategy_version="baseline-2",
                      tp1_r_mult=1.5, rr_min_strong=1.5, rr_min_medium=1.5)
        self.add_version("baseline-2")
        candidate = self.stage("baseline-2", config=locked)
        calls = []
        original = autopromote.replay_candidate

        def counting(store, config, candidate_id, horizon=None):
            calls.append(candidate_id)
            return {"shadow_results": 0, "report": {"eligible": False}}

        autopromote.replay_candidate = counting
        try:
            autopromote.prepare(self.store, self.config, {"auto_promote_enabled": True}, limit=1)
            second = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(len(calls), 1,
                         "a recorded stall must not burn a second full replay: %r" % calls)
        self.assertTrue(self.store.get("candidate_stall", candidate))
        self.assertEqual(len(second["stalled"]), 1)
        self.assertTrue(second["stalled"][0]["already_recorded"])

    def test_a_transient_stall_is_not_recorded(self):
        """A valid config with no snapshots yet can clear itself, so it must not be cached."""
        self.add_version("baseline-2")
        candidate = self.stage("baseline-2")
        original = autopromote.replay_candidate
        autopromote.replay_candidate = self.fake_replay(0)
        try:
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertFalse(result["stalled"][0]["permanent"])
        self.assertIsNone(self.store.get("candidate_stall", candidate),
                          "a transient stall must stay retryable")

    def test_a_replay_refusal_is_contained_to_that_candidate(self):
        self.add_version("baseline-2")
        self.add_version("baseline-3")
        self.stage("baseline-2")
        self.stage("baseline-3")
        original = autopromote.replay_candidate

        def refuse_for_two(store, config, candidate_id, horizon=None):
            if candidate_id.startswith("baseline-2"):
                raise ValueError("candidate config no longer matches the staged policy")
            return {"shadow_results": 5, "report": {"eligible": True}}

        autopromote.replay_candidate = refuse_for_two
        try:
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=5)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual([row["version"] for row in result["stalled"]], ["baseline-2"])
        self.assertEqual([row["version"] for row in result["prepared"]], ["baseline-3"],
                         "one bad candidate must not stop the others")

    def test_a_diagnosis_does_not_consume_the_replay_budget(self):
        """The limit bounds replays spent, so a cached diagnosis is free."""
        self.add_version("baseline-2")
        self.add_version("baseline-3")
        self.stage("baseline-2")
        self.stage("baseline-3")
        original = autopromote.replay_candidate
        autopromote.replay_candidate = self.fake_replay(0)
        try:
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=2)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(len(result["stalled"]), 2, "limit=2 permits both attempts")


if __name__ == "__main__":
    unittest.main()
