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
    def live_at(self, version):
        """Put the live config (file and memory) at `version`, as production has it.

        In production the file's `strategy_version` IS the active version - that is how the
        supervisor knows which identity to re-register each tick. A fixture where the file
        and the incumbent disagree would hide the very mismatch the last hop exists to fix.
        """
        self.config = dict(self.config, strategy_version=version)
        self.live.write_text(json.dumps(self.config), encoding="utf-8")
        return self.config

    def add_version(self, version, status="shadow", policy=None):
        # Register with the digest of the version's OWN derived config, as `strategist.stage`
        # does. A placeholder hash would make the fixture disagree with the config file on
        # disk, and every check that ties the two together (the last hop, the review binding)
        # would pass vacuously.
        return register(self.store, "baseline", version, "a" * 64, "market-2",
                        digest(policy if policy is not None else self.derived_config(version)),
                        status)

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

    def derived_config(self, version):
        """The config `strategist.py stage` derives for a version.

        A staged candidate is a FULL config whose `strategy_version` is the challenger's, and
        its digest IS the identity the review and the score are bound to. A fixture that
        registered a placeholder hash would hide every check that compares the two - which is
        exactly the comparison that makes the last hop verifiable.
        """
        return dict(self.config, strategy_version=version)

    def stage(self, version, candidate_id=None, policy_hash=None):
        """Register a staged candidate the way `strategist.py stage` really does.

        `stage()` writes only version/config_path/policy_hash - no strategy_id. So the
        fixture must NOT inject one, or it would hide the bug where `prepare()` looked up
        the registry with an empty strategy_id and skipped every candidate as
        "not registered".
        """
        candidate = candidate_id or (version + "-cid").ljust(32, "0")
        derived = self.derived_config(version)
        path = pathlib.Path(self.root) / "state" / "analytics" / "candidates" / (candidate + "-config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(derived), encoding="utf-8")
        self.store.put("candidate_stage", candidate,
                       {"candidate_id": candidate, "version": version,
                        "config_path": str(path),
                        "policy_hash": policy_hash or digest(derived),
                        "at": "2026-09-16T00:00:00+00:00"})
        return candidate

    def review(self, candidate_id, verdict, policy_hash=None):
        """Record a second-model verdict, as `strategist.py review --verdict` does.

        The hash comes from the STAGED record, exactly as production does: the verdict is
        bound to the revision that was staged, so it cannot be replayed against a different
        one.
        """
        staged = self.store.get("candidate_stage", candidate_id) or {}
        self.store.put("strategy_review", candidate_id,
                       {"candidate_id": candidate_id, "verdict": verdict,
                        "policy_hash": policy_hash or staged.get("policy_hash"),
                        "reviewer": "other-model",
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


class LastHopTests(Base):
    """Promotion must CHANGE THE RUNNING POLICY, not just relabel a version.

    Measured 2026-09-18 with a probe on this exact path: `apply()` called `adopt()` zero
    times, the live config was byte-identical after `promote_active`, and the decision still
    reported `applied: true`. Worse, the next `supervisor.tick` re-registers the version the
    FILE names (`register` keeps `active` exclusive) and retires the one just promoted, so
    the promotion was undone within a minute. Every test here would have passed before the
    fix if it only looked at statuses - so they look at the FILE.
    """

    def promote_active(self, version="baseline-2", incumbent="baseline-1"):
        self.live_at(incumbent)
        self.add_version(incumbent, "active")
        self.add_version(version, "canary")
        self.add_shadow_evidence(version, [10, 10, 10, 10])
        self.approve(version)
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "promote_active")
        return autopromote.apply(self.store, decision, config=self.config)

    def test_promotion_writes_the_staged_policy_to_the_live_config(self):
        result = self.promote_active()
        self.assertTrue(result["applied"])
        live = json.loads(self.live.read_text(encoding="utf-8"))
        # The file must name the promoted version, or the next supervisor tick re-registers
        # the old one and the promotion is silently undone.
        self.assertEqual(live["strategy_version"], "baseline-2")
        self.assertEqual(digest(live), digest(self.derived_config("baseline-2")),
                         "the file must be the STAGED policy, byte for byte")

    def test_the_adopted_policy_is_what_the_registry_now_agrees_with(self):
        """Otherwise `supervisor.register_active_strategy` halts on identity drift."""
        result = self.promote_active()
        live = json.loads(self.live.read_text(encoding="utf-8"))
        from strategy_registry import strategy_identity, strategy_key
        registered = self.store.get("strategy", strategy_key("baseline", "baseline-2"))
        self.assertEqual(registered["policy_hash"], digest(live),
                         "the version the file names must hash to the policy it carries")
        # And the promoted version is the one the file carries, so an unattended promotion
        # cannot leave the system running a policy no evidence covered.
        current = self.store.get("strategy", strategy_key("baseline", result["adopted"]))
        self.assertIsNotNone(current)

    def test_a_promotion_without_a_staged_config_is_refused(self):
        """Better to refuse than to activate a policy whose evidence nobody can point to."""
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "canary")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.review("c" * 32, "pass", policy_hash="h" * 64)     # review without a stage
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        if decision["action"] == "promote_active":
            with self.assertRaisesRegex(ValueError, "no staged candidate config"):
                autopromote.apply(self.store, decision, config=self.config)

    def test_a_stage_whose_file_no_longer_matches_its_hash_is_refused(self):
        """An edited staged file is not the revision the reviewer passed."""
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "canary")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        candidate = self.approve("baseline-2")
        staged = self.store.get("candidate_stage", candidate)
        edited = dict(self.derived_config("baseline-2"), tp1_r_mult=9.0)
        pathlib.Path(staged["config_path"]).write_text(json.dumps(edited), encoding="utf-8")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        self.assertEqual(decision["action"], "promote_active")
        with self.assertRaisesRegex(ValueError, "no staged candidate config"):
            autopromote.apply(self.store, decision, config=self.config)


class BackupTests(Base):
    """A write must leave something real to return to."""

    def test_the_superseded_config_is_stashed_before_it_is_replaced(self):
        self.live_at("baseline-1")
        self.add_version("baseline-1", "active")
        self.add_version("baseline-2", "canary")
        self.add_shadow_evidence("baseline-2", [10, 10, 10, 10])
        self.approve("baseline-2")
        decision = autopromote.decide(self.store, self.config, {"auto_promote_enabled": True})
        autopromote.apply(self.store, decision, config=self.config)
        # Keyed by the version the superseded config CARRIED, which is what a rollback of
        # the next promotion looks up.
        self.assertIsNotNone(adopt.rollback_config(self.store, "baseline-1"),
                             "rollback needs the superseded policy, not just its version name")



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
