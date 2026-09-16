"""The unattended promotion engine must obey its gates, and default to doing nothing.

This is the component that would change what strategy is LIVE without a human, so the
tests are about refusals as much as about actions:

  * absent policy -> `none` (wiring the cron cannot change live strategy by itself);
  * a challenger that fails the evidence gate is never advanced;
  * `active` is exclusive - promoting retires the incumbent rather than accumulating
    claimants (eleven versions once claimed it, silently blocking all promotion);
  * rollback needs enough settled trades on BOTH versions, fires at most once per
    promotion, and records the numbers that justified it.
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
import adopt                            # noqa: E402

# A realistic live config: adopt() validates whatever it writes, so the fixture must be a
# config the validator accepts rather than a minimal dict.
LIVE_CONFIG = json.loads((ROOT / "state" / "config.json").read_text(encoding="utf-8"))
from common import Store, digest       # noqa: E402
from strategy_registry import (list_strategies, register,  # noqa: E402
                               strategy_identity, strategy_key)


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
        self.live = live

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- helpers -------------------------------------------------------------
    def add_version(self, version, status="shadow", policy=None):
        return register(self.store, "baseline", version, "a" * 64, "market-2",
                        digest(policy or {"v": version}), status)

    def add_shadow_evidence(self, version, net_pnls, simulation_version=None):
        """Shadow results that a score can be computed from."""
        from strategy_registry import EVIDENCE_MODEL_VERSION
        strategy = self.store.get("strategy", strategy_key("baseline", version))
        expected = strategy_identity(strategy)
        for index, pnl in enumerate(net_pnls):
            self.store.put("shadow_result", "%s-%d" % (version, index),
                           {"schema_version": 2, "shadow_id": "%s-%d" % (version, index),
                            "strategy_id": "baseline", "strategy_version": version,
                            "strategy_hash": expected,
                            "simulation_version": simulation_version or EVIDENCE_MODEL_VERSION,
                            "net_pnl": pnl}, immutable=True)

    def stage(self, version, candidate_id=None, policy_hash=None):
        """Register a staged candidate the way `strategist.py stage` really does.

        `stage()` writes only version/config_path/policy_hash - no strategy_id. So the
        fixture must NOT inject one, or it would hide the bug where `prepare()` looked up
        the registry with an empty strategy_id and skipped every candidate as
        "not registered".
        """
        candidate = candidate_id or (version + "-cid").ljust(32, "0")
        derived = dict(self.config, strategy_version=version)
        path = pathlib.Path(self.root) / "state" / "analytics" / "candidates" / (candidate + "-config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(derived), encoding="utf-8")
        self.store.put("candidate_stage", candidate,
                       {"candidate_id": candidate, "version": version,
                        "config_path": str(path),
                        "policy_hash": policy_hash or "h" * 64,
                        "at": "2026-09-16T00:00:00+00:00"})
        return candidate

    def review(self, candidate_id, verdict, policy_hash=None):
        """Record a second-model verdict, as `strategist.py review --verdict` does."""
        self.store.put("strategy_review", candidate_id,
                       {"candidate_id": candidate_id, "verdict": verdict,
                        "policy_hash": policy_hash or "h" * 64, "reviewer": "other-model",
                        "at": "2026-09-16T00:00:00+00:00"})
        return candidate_id

    def approve(self, version, candidate_id=None):
        """Stage + a bound second-model pass: the precondition promotion now requires."""
        candidate = self.stage(version, candidate_id)
        self.review(candidate, "pass")
        return candidate

    def stash_config(self, version, config=None):
        """The precondition `adopt` creates in production: the superseded policy is kept."""
        self.store.put("config_history", version,
                       {"version": version, "config": config or self.config,
                        "policy_hash": digest(config or self.config)})

    def add_live_results(self, version, net_pnls):
        strategy = self.store.get("strategy", strategy_key("baseline", version))
        expected = strategy_identity(strategy)
        for index, pnl in enumerate(net_pnls):
            self.store.put("trade_result", "%s-live-%d" % (version, index),
                           {"schema_version": 2, "strategy_hash": expected,
                            "net_pnl": pnl, "closed_at": "2026-09-16T0%d:00:00+00:00" % index},
                           immutable=True)


class DefaultOffTests(Base):
    def test_absent_policy_does_nothing(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        decision = autopromote.decide(self.store, self.config, {})
        self.assertEqual(decision["action"], "none")
        self.assertIn("disabled", decision["reason"])

    def test_applying_a_none_decision_is_a_no_op(self):
        result = autopromote.apply(self.store, {"action": "none"})
        self.assertFalse(result["applied"])


class ChallengerGateTests(Base):
    def test_an_ineligible_challenger_is_not_advanced(self):
        self.add_version("baseline-2", "shadow")
        # Losing shadow results: the gate must refuse to advance it.
        self.add_shadow_evidence("baseline-2", [-10] * 8)
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "none")

    def test_an_eligible_challenger_advances_to_canary(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.approve("baseline-2")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "promote_canary")
        self.assertEqual(decision["version"], "baseline-2")

    def test_evidence_from_the_wrong_model_version_does_not_count(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10] * 8, simulation_version="execution-model-0")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "none",
                         "stale evidence must not satisfy the gate")


class PrepareEvidenceTests(Base):
    """A staged candidate must get its OWN evidence, or the loop stalls invisibly."""

    def test_prepare_does_nothing_while_auto_promotion_is_off(self):
        self.add_version("baseline-2", "shadow")
        self.stage("baseline-2")
        result = autopromote.prepare(self.store, self.config, {})
        self.assertEqual(result["prepared"], [])
        self.assertIn("disabled", result["reason"])

    def test_a_candidate_that_is_already_decided_is_skipped(self):
        self.add_version("baseline-2", "active")
        self.stage("baseline-2")
        result = autopromote.prepare(self.store, self.config,
                                     {"auto_promote_enabled": True}, limit=5)
        self.assertEqual(result["prepared"], [])
        self.assertEqual(result["skipped"][0]["reason"], "already decided")

    def test_a_candidate_with_enough_evidence_is_not_replayed_again(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.stage("baseline-2")
        result = autopromote.prepare(self.store, self.config,
                                     {"auto_promote_enabled": True}, limit=5)
        self.assertEqual(result["prepared"], [],
                         "replaying a candidate that already cleared the sample gate is waste")
        self.assertEqual(result["skipped"][0]["reason"], "already has enough evidence")

    def test_missing_evidence_is_generated_for_a_staged_shadow(self):
        calls = []
        original = autopromote.replay_candidate

        def fake(store, config, candidate_id, horizon=None):
            calls.append(candidate_id)
            return {"shadow_results": 1620, "report": {"eligible": False}}

        autopromote.replay_candidate = fake
        try:
            self.add_version("baseline-2", "shadow")
            candidate = self.stage("baseline-2")
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(calls, [candidate])
        self.assertEqual(result["prepared"][0]["version"], "baseline-2")
        self.assertEqual(result["prepared"][0]["shadow_results"], 1620)
        self.assertFalse(result["prepared"][0]["eligible"],
                         "generating evidence must not imply the candidate passed")

    def test_a_stage_without_strategy_id_still_resolves_the_registry_entry(self):
        """`stage()` records no strategy_id; prepare() must not therefore skip it."""
        calls = []
        original = autopromote.replay_candidate
        autopromote.replay_candidate = lambda *a, **k: (calls.append(a[2]),
                                                        {"shadow_results": 7, "report": {}})[1]
        try:
            self.add_version("baseline-2", "shadow")
            candidate = self.stage("baseline-2")
            staged = self.store.get("candidate_stage", candidate)
            self.assertNotIn("strategy_id", staged,
                             "if stage() ever starts writing strategy_id this test is moot")
            result = autopromote.prepare(self.store, self.config,
                                         {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(len(calls), 1)
        self.assertNotIn("not registered", json.dumps(result.get("skipped", [])))

    def test_the_limit_is_respected(self):
        for version in ("baseline-2", "baseline-3"):
            self.add_version(version, "shadow")
            self.stage(version)
        calls = []
        original = autopromote.replay_candidate
        autopromote.replay_candidate = lambda *a, **k: (calls.append(a[2]),
                                                        {"shadow_results": 1, "report": {}})[1]
        try:
            autopromote.prepare(self.store, self.config,
                                {"auto_promote_enabled": True}, limit=1)
        finally:
            autopromote.replay_candidate = original
        self.assertEqual(len(calls), 1, "a full replay is minutes of work; bound the tick")


class ReviewGateTests(Base):
    """A model must not have sole authority: a second model clears the revision first."""

    def stage(self, version, candidate_id="c" * 32, policy_hash=None):
        return Base.stage(self, version, candidate_id, policy_hash)

    def test_an_eligible_challenger_without_a_review_is_not_advanced(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.stage("baseline-2")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "none",
                         "evidence alone must not be enough while a review is required")

    def test_a_rejected_review_blocks_promotion(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        candidate = self.stage("baseline-2")
        self.review(candidate, "reject")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "none")

    def test_a_pass_bound_to_a_different_revision_does_not_count(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        candidate = self.stage("baseline-2", policy_hash="a" * 64)
        self.review(candidate, "pass", policy_hash="b" * 64)      # stale revision
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "none",
                         "a pass must only count for the revision it was written against")

    def test_a_bound_pass_lets_the_challenger_advance(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        candidate = self.stage("baseline-2")
        self.review(candidate, "pass")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "promote_canary")

    def test_reviews_can_be_waived_explicitly(self):
        self.add_version("baseline-2", "shadow")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.stage("baseline-2")
        decision = autopromote.decide(self.store, self.config,
                                      {"auto_promote_enabled": True, "require_review": False})
        self.assertEqual(decision["action"], "promote_canary")


class ExclusivityTests(Base):
    def test_registering_an_active_retires_the_predecessor(self):
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "active")
        active = [row["version"] for row in list_strategies(self.store) if row["status"] == "active"]
        self.assertEqual(active, ["baseline-2"],
                         "`active` is an exclusive slot; claimants must not accumulate")

    def test_an_eligible_canary_replaces_the_incumbent(self):
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "canary")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.approve("baseline-2")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "promote_active")
        self.assertEqual(decision["retire"], "baseline-1")

    def test_applying_an_active_promotion_leaves_exactly_one_active(self):
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "canary")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.approve("baseline-2")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        autopromote.apply(self.store, decision)
        active = [row["version"] for row in list_strategies(self.store) if row["status"] == "active"]
        self.assertEqual(active, ["baseline-2"])


class RollbackTests(Base):
    def policy(self, **overrides):
        value = {"auto_promote_enabled": True, "rollback_min_samples": 3,
                 "rollback_margin_usdt": 0.02}
        value.update(overrides)
        return value

    def test_no_rollback_without_enough_settled_trades(self):
        self.add_version("baseline-1", "retired")
        self.add_version("baseline-2", "active")
        self.add_live_results("baseline-1", [0.10, 0.10, 0.10])
        self.add_live_results("baseline-2", [-0.20, -0.20])          # only two
        decision = autopromote.decide(self.store, self.config, self.policy())
        self.assertEqual(decision["action"], "none")

    def test_rollback_when_the_incumbent_is_worse_than_the_version_it_replaced(self):
        self.add_version("baseline-1", "retired")
        self.add_version("baseline-2", "active")
        self.add_live_results("baseline-1", [0.10, 0.12, 0.11])
        self.add_live_results("baseline-2", [-0.20, -0.18, -0.22])
        decision = autopromote.decide(self.store, self.config, self.policy())
        self.assertEqual(decision["action"], "rollback")
        self.assertEqual(decision["incumbent"]["version"], "baseline-2")
        self.assertEqual(decision["baseline"]["version"], "baseline-1")

    def test_no_rollback_when_the_difference_is_within_the_margin(self):
        self.add_version("baseline-1", "retired")
        self.add_version("baseline-2", "active")
        self.add_live_results("baseline-1", [0.100, 0.100, 0.100])
        self.add_live_results("baseline-2", [0.095, 0.095, 0.095])   # 0.005 worse < 0.02
        decision = autopromote.decide(self.store, self.config, self.policy())
        self.assertNotEqual(decision["action"], "rollback")

    def test_applying_a_rollback_restores_the_previous_version_and_records_it(self):
        self.add_version("baseline-1", "retired")
        self.add_version("baseline-2", "active")
        self.add_live_results("baseline-1", [0.10, 0.12, 0.11])
        self.add_live_results("baseline-2", [-0.20, -0.18, -0.22])
        self.add_shadow_evidence("baseline-1", [10, 10, 10, 10])
        self.stash_config("baseline-1")
        decision = autopromote.decide(self.store, self.config, self.policy())
        result = autopromote.apply(self.store, decision, config=self.config)
        self.assertTrue(result["applied"])
        # Append-only: the reverted policy is adopted under a NEW version, and the live
        # config's values are back to baseline-1's.
        recovered = json.loads(self.live.read_text(encoding="utf-8"))
        self.assertEqual(recovered["strategy_version"], result["adopted"])
        self.assertEqual(recovered["rr_min_medium"], self.config["rr_min_medium"])
        active = [row["version"] for row in list_strategies(self.store) if row["status"] == "active"]
        self.assertEqual(active, [result["adopted"]])
        events = [e for e in self.store.events(kind="strategy_rollback")]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["from"], "baseline-2")

    def test_a_version_is_never_rolled_back_twice(self):
        self.add_version("baseline-1", "retired")
        self.add_version("baseline-2", "active")
        self.add_live_results("baseline-1", [0.10, 0.12, 0.11])
        self.add_live_results("baseline-2", [-0.20, -0.18, -0.22])
        self.add_shadow_evidence("baseline-1", [10, 10, 10, 10])
        self.stash_config("baseline-1")
        autopromote.apply(self.store, autopromote.decide(self.store, self.config, self.policy()),
                          config=self.config)
        self.config = json.loads(self.live.read_text(encoding="utf-8"))
        # Put the worse version back in charge; the rollback marker must stop a second
        # reversal of the same promotion, or the two versions would oscillate forever.
        self.store.put("strategy_status", strategy_key("baseline", "baseline-1"),
                       {"status": "retired", "updated_at": "2026-09-16T00:00:00+00:00"})
        self.store.put("strategy_status", strategy_key("baseline", "baseline-2"),
                       {"status": "active", "updated_at": "2026-09-16T00:00:00+00:00"})
        decision = autopromote.decide(self.store, self.config, self.policy())
        self.assertNotEqual(decision["action"], "rollback")


if __name__ == "__main__":
    unittest.main()
