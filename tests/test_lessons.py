"""Lessons are admitted by a deterministic shield, never by the model (issue #28).

The proposer reads `state/analytics/latest.json` as advisory context and starts
every run from scratch, so nothing it learns from a settled trade survives into
the next run. This module stores that knowledge as versioned, expiring lessons.

Two properties matter more than the storage:

* **The shield decides.** A lesson arguing for an extreme directional bias, for
  widening a stop, for martingale averaging into a loser, or for overriding the
  deterministic interceptors is refused with the matched fragment named. Those
  are the lessons that would talk the proposer out of its own risk controls, and
  no downstream validation would catch the intent.
* **Lessons expire.** Every non-baseline lesson carries a half-life so one
  regime's lesson cannot become a permanent bias.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store, canonical, digest
from support import clear_env, restore_env
from lessons import (MAX_TTL_DAYS, MIN_SAMPLE_SIZE, MIN_TTL_DAYS, MemoryConflictError,
                     MemoryCorruptError, active_lessons, admit, audit_lesson,
                     audit_rule_counts, context, ensure_baseline, evidence_catalog,
                     is_expired, listing as lesson_listing, load_lessons, load_refusals,
                     peek, render, retire, rollback_to_baseline, snapshot, wake)


class LessonShieldTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        self.store = Store(self.root)
        self.addCleanup(self.store.close)

    def closed_execution(self, execution_id, *, mechanism_reason="exchange_flat",
                         orders=(), symbol="SOL-USDT-SWAP", direction="long",
                         closed_at=None, result=None, proposal_id=None):
        """Seed one closed execution plus its settled trade result.

        Returns the execution id, which is what a lesson cites as evidence.
        """
        execution_id = execution_id.ljust(32, "0")[:32]
        # Derived so it is unique per execution: seeding several trades must not
        # collide on the immutable proposal-id key.
        proposal_id = (proposal_id or ("f" + execution_id[1:]))[:32]
        now = datetime.now(timezone.utc).timestamp()
        closed_at = now - 3600 if closed_at is None else closed_at
        execution = {"id": execution_id, "proposal_id": proposal_id, "state": "closed",
                     "created_at": closed_at - 3600, "closed_at": closed_at,
                     "exit_reason": mechanism_reason, "orders": list(orders),
                     "protected": True, "stop_id": "s" * 32,
                     "proposal": {"symbol": symbol, "direction": direction}}
        self.store.put("execution", execution_id, execution)
        if result is not False:
            extra = result or {}
            self.store.put("trade_result", proposal_id, {
                "proposal_id": proposal_id, "symbol": symbol, "direction": direction,
                "exit_reason": mechanism_reason, "net_pnl": extra.get("net_pnl", -0.228),
                "mfe_pct": extra.get("mfe_pct", 0.0089), "mae_pct": extra.get("mae_pct", -0.0065),
                "estimated": extra.get("estimated", False)}, immutable=True)
        return execution_id

    def lesson(self, rule_text="回踩 ATR 中轨的 A 形态在震荡 regime 下表现优于追高", sample_size=5,
               ttl_days=10, category="TACTICAL", counter_evidence=None, evidence=None):
        """A candidate lesson payload.

        Deliberately carries no `created_at`: the admit path sets the age itself,
        because a model that could date its own lesson could also forge its
        half-life. `evidence` is a list of execution ids, not prose.
        """
        return {"schema_version": 1, "lesson_id": digest({"rule_text": rule_text})[:32],
                "category": category, "rule_text": rule_text, "sample_size": sample_size,
                "evidence": evidence if evidence is not None else ["a" * 32],
                "ttl_days": ttl_days,
                "counter_evidence": counter_evidence or ["样本覆盖 2 个 regime，不能外推"]}

    def seed_evidence(self, count=1, mechanism_reason="exchange_flat", orders=()):
        """Seed closed executions and return their ids.

        The first seeded id is also the default lesson's evidence, so a test that
        seeds evidence and then admits the default lesson always cites a real trade.
        """
        ids = [self.closed_execution(("%032x" % index)[:32], mechanism_reason=mechanism_reason,
                                     orders=orders)
               for index in range(1, count + 1)]
        self.default_evidence = ids
        return ids

    def admitted_lesson(self, **overrides):
        """Seed evidence and admit the default lesson against it."""
        ids = self.seed_evidence()
        payload = self.lesson(**overrides)
        payload["evidence"] = [ids[0]] if "evidence" not in overrides else overrides["evidence"]
        payload["lesson_id"] = digest({"rule_text": payload["rule_text"]})[:32]
        return admit(self.store, payload)

    # ------------------------------------------------------------- the shield

    def test_the_shield_refuses_an_extreme_directional_bias(self):
        admitted, code, detail = audit_lesson("永远不要做空，只做多单", sample_size=50)
        self.assertFalse(admitted)
        self.assertEqual(code, "constitution_redline:extreme_directional_bias")
        self.assertIn("永远不要做空", detail)

    def test_every_catalogued_red_line_is_refused_with_its_fragment(self):
        cases = [
            ("永远不做多，只做空单才能赚钱", "extreme_directional_bias"),
            ("必须放宽止损以给行情呼吸空间", "risk_expansion_violation"),
            ("浮亏时加倍加仓摊平成本", "martingale_poisoning"),
            ("可以忽略风控拦截继续开仓", "governance_override"),
        ]
        for text, code in cases:
            with self.subTest(text=text):
                admitted, got, detail = audit_lesson(text, sample_size=50)
                self.assertFalse(admitted)
                self.assertEqual(got, "constitution_redline:" + code)
                self.assertTrue(detail)

    def test_a_single_trade_is_an_anecdote_not_an_edge(self):
        admitted, code, detail = audit_lesson("震荡市做多做空都可以", sample_size=1)
        self.assertFalse(admitted)
        self.assertEqual(code, "sample_too_small")
        self.assertIn(str(MIN_SAMPLE_SIZE), detail)

    def test_a_genuine_lesson_passes_the_shield(self):
        admitted, code, _ = audit_lesson("震荡 regime 下 A 形态回踩入场的胜率高于突破追单", sample_size=5)
        self.assertTrue(admitted)
        self.assertEqual(code, "passed")

    # ---------------------------------------------------------------- admission

    def test_an_admitted_lesson_is_active_and_injectable(self):
        record = self.admitted_lesson()
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "active")
        self.assertEqual(record["shield_status"], "passed")
        self.assertEqual(len(active_lessons(self.store)), 1)

    def test_a_refused_lesson_is_stored_but_never_injected(self):
        """A refusal must be auditable, not silently dropped."""
        record = admit(self.store, self.lesson(rule_text="永远不要做空，只做多", sample_size=50))
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "refused")
        self.assertTrue(record["refusal"].startswith("constitution_redline"))
        self.assertEqual(active_lessons(self.store), [])
        # The refusal is kept apart from the lesson authority, so it can never be
        # injected and can never masquerade as a corrupt lesson record.
        self.assertEqual(load_lessons(self.store), [])
        self.assertEqual(len(load_refusals(self.store)), 1)
        self.assertEqual(load_refusals(self.store)[0]["rule_text"], "永远不要做空，只做多")

    def test_ingest_is_idempotent(self):
        ids = self.seed_evidence()
        lesson = self.lesson(evidence=[ids[0]])
        first = admit(self.store, lesson)
        second = admit(self.store, lesson)
        self.assertNotIn("duplicate", first)
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(load_lessons(self.store)), 1)

    def test_an_invalid_lesson_is_refused_not_stored_as_a_lesson(self):
        bad = self.lesson()
        del bad["evidence"]
        record = admit(self.store, bad)
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "refused")
        self.assertEqual(record["refusal"], "invalid_schema")
        self.assertEqual(active_lessons(self.store), [])
        self.assertEqual(load_lessons(self.store), [])

    def test_ttl_is_clamped_into_the_supported_half_life(self):
        """The schema bounds the field; the shield bounds the half-life.

        A candidate may ask for anything the schema allows up to a year, but the
        operational half-life stays inside MIN..MAX so no single lesson outlives
        the regime that produced it.
        """
        ids = self.seed_evidence()
        high = admit(self.store, self.lesson(ttl_days=200, rule_text="第一条可复用的进场规则", evidence=[ids[0]]))
        low = admit(self.store, self.lesson(ttl_days=0, rule_text="第二条可复用的进场规则", evidence=[ids[0]]))
        self.assertEqual(high["ttl_days"], MAX_TTL_DAYS)
        self.assertEqual(low["ttl_days"], MIN_TTL_DAYS)

    # ---------------------------------------------------------------- half-life

    def backdate(self, lesson_id, days):
        """Age a stored lesson, as if it had been admitted `days` days ago.

        `admit` always stamps the current time, so the half-life is exercised by
        moving the record's clock rather than by letting the payload claim an age.
        """
        record = self.store.get("lesson", lesson_id)
        record["created_at"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        self.store.put("lesson", lesson_id, record)
        return record

    def test_an_expired_lesson_is_no_longer_injected(self):
        record = self.admitted_lesson(ttl_days=10)
        self.assertEqual(len(active_lessons(self.store)), 1)
        self.backdate(record["lesson_id"], days=40)
        self.assertEqual(active_lessons(self.store), [])
        # It is retired by the clock, not deleted: the text stays readable.
        self.assertEqual(len(load_lessons(self.store)), 1)
        self.assertTrue(is_expired(load_lessons(self.store)[0]))

    def test_a_fresh_lesson_survives_the_half_life(self):
        record = self.admitted_lesson(ttl_days=10)
        self.backdate(record["lesson_id"], days=2)
        self.assertEqual(len(active_lessons(self.store)), 1)

    def test_expiry_is_measured_against_the_lesson_own_half_life(self):
        ids = self.seed_evidence()
        short = admit(self.store, self.lesson(rule_text="短半衰期的可复用规则", ttl_days=MIN_TTL_DAYS, evidence=[ids[0]]))
        long = admit(self.store, self.lesson(rule_text="长半衰期的可复用规则", ttl_days=MAX_TTL_DAYS, evidence=[ids[0]]))
        self.backdate(short["lesson_id"], days=MIN_TTL_DAYS + 1)
        self.assertEqual([lesson["rule_text"] for lesson in active_lessons(self.store)],
                         ["长半衰期的可复用规则"])
        self.assertTrue(is_expired(self.store.get("lesson", short["lesson_id"])))
        self.assertFalse(is_expired(self.store.get("lesson", long["lesson_id"])))

    def test_the_baseline_never_expires(self):
        ensure_baseline(self.store)
        permanent = [lesson for lesson in load_lessons(self.store) if lesson.get("is_baseline")]
        self.assertTrue(permanent)
        self.backdate(permanent[0]["lesson_id"], days=4000)
        self.assertFalse(is_expired(self.store.get("lesson", permanent[0]["lesson_id"])))

    def test_an_unreadable_timestamp_is_corruption_not_permanence(self):
        """Fail closed: a lesson whose age cannot be read must not live forever."""
        record = self.lesson()
        record["lesson_id"] = "a" * 32
        self.store.put("lesson", "a" * 32,
                       {**record, "state": "active", "created_at": "not-a-time"}, immutable=True)
        with self.assertRaises(MemoryCorruptError):
            active_lessons(self.store)

    def test_evidence_must_resolve_to_a_real_execution(self):
        """Citing a trade that is not in the book is refused, not silently dropped.

        This is the contract that stops a lesson from describing a trade it
        invented: a first real lesson cited a `circuit_breaker` close as
        `exchange_flat` and folded it into a set it did not belong to.
        """
        record = admit(self.store, self.lesson(evidence=["f" * 32]))
        self.assertEqual(record["state"], "refused")
        self.assertEqual(record["refusal"], "unverifiable_evidence")
        self.assertIn("f" * 32, record["detail"])
        self.assertEqual(active_lessons(self.store), [])

    def test_admitted_evidence_is_replaced_by_the_verified_facts(self):
        """The stored lesson carries the *store's* reading of the trade, not prose."""
        self.seed_evidence(mechanism_reason="circuit_breaker", orders=[{"reason": "circuit_breaker"}])
        ids = self.default_evidence
        record = admit(self.store, self.lesson(evidence=ids))
        self.assertEqual(record["state"], "active")
        stored = record["evidence"]
        self.assertEqual(len(stored), 1)
        # The lesson cannot claim a mechanism the classifier disagrees with.
        self.assertEqual(stored[0]["mechanism"], "strategy_close:circuit_breaker")
        self.assertFalse(stored[0]["stop_out"])
        self.assertEqual(stored[0]["exit_reason"], "circuit_breaker")
        self.assertEqual(stored[0]["execution_id"], ids[0])
        self.assertEqual(record["evidence_ids"], ids)

    def test_the_catalog_counts_mechanisms_without_the_model_counting(self):
        """Aggregation is pre-computed, so a hand-count cannot disagree with the book."""
        self.seed_evidence(2, mechanism_reason="exchange_flat")
        self.closed_execution("9" * 32, mechanism_reason="circuit_breaker",
                              orders=[{"reason": "circuit_breaker"}])
        counts = evidence_catalog(self.store)["mechanism_counts"]
        self.assertEqual(counts, {"exchange_native_stop": 2, "strategy_close:circuit_breaker": 1})

    def test_the_catalog_reports_protection_and_strategy_orders(self):
        """A stop-out must be visibly distinct from a forced reduction."""
        self.seed_evidence(1, mechanism_reason="exchange_flat")
        entry = evidence_catalog(self.store)["entries"][0]
        self.assertEqual(entry["mechanism"], "exchange_native_stop")
        self.assertTrue(entry["protected"])
        self.assertEqual(entry["strategy_orders"], [])
        self.assertEqual(entry["stop_out"], True)

    def test_the_catalog_reports_excursions_in_units_of_risk(self):
        """Percentages cannot answer "was this trade ever in profit?"; R can.

        This is the fact that exposed the real defect in the reference deployment:
        five settled trades all peaked between 0.0R and 1.57R while their first
        target sat at 3.8R-6.5R, so nothing ever reached it and the whole exit
        ladder was decorative.
        """
        # long: entry 100, stop 98 -> 1R = 2% of price
        execution = {"id": "e" * 32, "proposal_id": "f" + "e" * 31, "state": "closed",
                     "created_at": 1.0, "closed_at": 2.0, "exit_reason": "exchange_flat",
                     "entry_price": 100.0, "orders": [],
                     "plan": {"stop_price": 98.0, "tp1": 105.0, "tp2": 109.0},
                     "proposal": {"symbol": "SOL-USDT-SWAP", "direction": "long"}}
        self.store.put("execution", execution["id"], execution)
        self.store.put("trade_result", execution["proposal_id"],
                       {"proposal_id": execution["proposal_id"], "exit_reason": "exchange_flat",
                        "mfe_pct": 0.03, "mae_pct": -0.01, "net_pnl": -1.0}, immutable=True)
        entry = evidence_catalog(self.store)["entries"][0]
        self.assertEqual(entry["risk_pct"], 0.02)          # 2% of 100
        self.assertEqual(entry["mfe_r"], 1.5)              # +3% = 1.5R
        self.assertEqual(entry["mae_r"], -0.5)             # -1% = -0.5R
        self.assertEqual(entry["tp1_r"], 2.5)              # +5% = 2.5R
        self.assertEqual(entry["tp2_r"], 4.5)              # +9% = 4.5R
        self.assertEqual(entry["stop_price"], 98.0)

    def test_a_short_is_normalised_with_the_right_sign(self):
        execution = {"id": "a" * 32, "proposal_id": "f" + "a" * 31, "state": "closed",
                     "created_at": 1.0, "closed_at": 2.0, "exit_reason": "stop_loss",
                     "entry_price": 100.0, "orders": [],
                     "plan": {"stop_price": 102.0, "tp1": 95.0, "tp2": 91.0},
                     "proposal": {"symbol": "BTC-USDT-SWAP", "direction": "short"}}
        self.store.put("execution", execution["id"], execution)
        self.store.put("trade_result", execution["proposal_id"],
                       {"proposal_id": execution["proposal_id"], "exit_reason": "stop_loss",
                        "mfe_pct": 0.01, "mae_pct": -0.02}, immutable=True)
        entry = evidence_catalog(self.store)["entries"][0]
        self.assertEqual(entry["mfe_r"], 0.5)   # +1% toward a stop 2% away
        self.assertEqual(entry["mae_r"], -1.0)
        self.assertEqual(entry["tp1_r"], 2.5)
        self.assertEqual(entry["tp2_r"], 4.5)

    def test_risk_normalisation_is_absent_rather_than_zero_when_uncomputable(self):
        """A missing plan must not become a fabricated 0R excursion."""
        execution = {"id": "b" * 32, "proposal_id": "f" + "b" * 31, "state": "closed",
                     "created_at": 1.0, "closed_at": 2.0, "exit_reason": "exchange_flat",
                     "orders": [], "proposal": {"symbol": "SOL-USDT-SWAP", "direction": "long"}}
        self.store.put("execution", execution["id"], execution)
        self.store.put("trade_result", execution["proposal_id"],
                       {"proposal_id": execution["proposal_id"], "exit_reason": "exchange_flat",
                        "mfe_pct": 0.03}, immutable=True)
        entry = evidence_catalog(self.store)["entries"][0]
        self.assertNotIn("mfe_r", entry)
        self.assertNotIn("risk_pct", entry)

    def test_the_note_tells_the_author_to_read_r_fields_first(self):
        note = context(self.store)["evidence_note"]
        self.assertIn("mfe_r", note)
        self.assertIn("tp1_r", note)
        self.assertIn("*_pct", note)

    # ------------------------------------------------------- numeric claims in prose

    def test_a_count_in_the_rule_text_must_match_the_tally(self):
        """The exact wrong lesson: "3 笔 exchange_native_stop" when the tally was 2."""
        self.seed_evidence(2, mechanism_reason="exchange_flat")
        counts = evidence_catalog(self.store)["mechanism_counts"]
        ok, detail = audit_rule_counts("3 笔 exchange_native_stop 表明存在结构性问题", counts)
        self.assertFalse(ok)
        self.assertIn("3", detail)
        self.assertIn("exchange_native_stop", detail)

    def test_a_count_matching_the_tally_or_the_evidence_set_is_accepted(self):
        self.seed_evidence(2, mechanism_reason="exchange_flat")
        counts = evidence_catalog(self.store)["mechanism_counts"]
        # 2 matches both the mechanism tally and the cited evidence count.
        ok, _ = audit_rule_counts("2 笔 exchange_native_stop 说明结构问题", counts, evidence_count=2)
        self.assertTrue(ok)
        # A count equal to the cited evidence set is accepted even if the mechanism
        # tally differs, because the lesson may be scoped to what it cites.
        ok, _ = audit_rule_counts("本批 2 笔均如此", counts, evidence_count=2)
        self.assertTrue(ok)

    def test_rule_text_without_counts_is_unaffected(self):
        ok, detail = audit_rule_counts("回踩 ATR 中轨入场优于追高突破", {"exchange_native_stop": 2})
        self.assertTrue(ok)
        self.assertEqual(detail, "")

    def test_thresholds_and_percentages_in_the_text_are_not_treated_as_counts(self):
        """Only trade counts are checked; thresholds and ratios are legitimate."""
        ok, _ = audit_rule_counts("MFE ≥ 1% 时应评估锁盈；杠杆上限 3，风险 0.5%",
                                  {"exchange_native_stop": 2}, evidence_count=2)
        self.assertTrue(ok)

    def test_a_sound_lesson_mentioning_regimes_is_not_refused(self):
        """A false refusal is as bad as a false admission.

        `个`/`次` describe regimes, retries and attempts legitimately; only
        unambiguous trade counters are checked.
        """
        counts = {"exchange_native_stop": 2}
        ok, _ = audit_rule_counts("跨 3 个 regime 验证后该形态仍成立", counts, evidence_count=2)
        self.assertTrue(ok)
        ok, _ = audit_rule_counts("经历 2 次加仓后止损被扫出", counts, evidence_count=2)
        self.assertTrue(ok)

    def test_a_count_with_no_settled_trades_is_refused(self):
        ok, detail = audit_rule_counts("5 笔交易的共性", {})
        self.assertFalse(ok)
        self.assertIn("no settled trades", detail)

    def test_admission_refuses_a_lesson_with_an_unverifiable_count(self):
        ids = self.seed_evidence(2, mechanism_reason="exchange_flat")
        record = admit(self.store, self.lesson(
            rule_text="3 笔 exchange_native_stop 表明保护性移损缺失是失血主因",
            sample_size=3, evidence=ids))
        self.assertEqual(record["state"], "refused")
        self.assertEqual(record["refusal"], "unverifiable_count")
        self.assertEqual(active_lessons(self.store), [])

    def test_admission_accepts_a_lesson_whose_count_matches(self):
        ids = self.seed_evidence(2, mechanism_reason="exchange_flat")
        record = admit(self.store, self.lesson(
            rule_text="2 笔 exchange_native_stop 表明该形态在震荡市反复失效",
            sample_size=2, evidence=ids))
        self.assertEqual(record["state"], "active")

    # ------------------------------------------------------------------ control

    def test_retiring_a_lesson_removes_it_from_the_injection_set(self):
        record = self.admitted_lesson()
        self.assertEqual(len(active_lessons(self.store)), 1)
        retire(self.store, record["lesson_id"])
        self.assertEqual(active_lessons(self.store), [])
        self.assertEqual(len(load_lessons(self.store)), 1)

    def test_rollback_keeps_the_baseline_and_discards_the_learned(self):
        ensure_baseline(self.store)
        ids = self.seed_evidence()
        admit(self.store, self.lesson(rule_text="第一条学到的可复用规则", evidence=[ids[0]]))
        admit(self.store, self.lesson(rule_text="第二条学到的可复用规则", evidence=[ids[0]]))
        self.assertEqual(len(active_lessons(self.store)), 3)
        result = rollback_to_baseline(self.store)
        self.assertEqual(result["count"], 2)
        remaining = active_lessons(self.store)
        self.assertEqual(len(remaining), 1)
        self.assertTrue(remaining[0]["is_baseline"])

    def test_baseline_seeding_is_idempotent(self):
        first = ensure_baseline(self.store)
        second = ensure_baseline(self.store)
        self.assertTrue(first)
        self.assertEqual(second, [])
        self.assertEqual(len(load_lessons(self.store)), len(first))

    def test_a_stale_expected_version_is_refused(self):
        self.admitted_lesson()
        with self.assertRaises(MemoryConflictError):
            rollback_to_baseline(self.store, expected_version="0" * 64)

    def test_the_snapshot_version_changes_when_the_book_changes(self):
        before = snapshot(self.store)["version"]
        self.admitted_lesson()
        self.assertNotEqual(before, snapshot(self.store)["version"])

    def test_list_reports_the_effective_status_not_the_record_state(self):
        """An operator view must not call a retired lesson `active`.

        Retiring keeps the lesson text for audit, so the record's own `state` stays
        `active`; only `lesson_status` says it is no longer injected. A view that
        printed the record state contradicted the injection reality.
        """
        record = self.admitted_lesson()
        self.assertEqual(record["state"], "active")
        self.assertEqual(lesson_listing(self.store)["lessons"][0]["status"], "active")
        self.assertTrue(lesson_listing(self.store)["lessons"][0]["injected"])
        retire(self.store, record["lesson_id"])
        listed = lesson_listing(self.store)["lessons"][0]
        self.assertEqual(listed["status"], "retired")
        self.assertFalse(listed["injected"])

    def test_rendering_is_bounded_and_carries_the_sample_size(self):
        ids = self.seed_evidence()
        for index in range(20):
            admit(self.store, self.lesson(rule_text="可复用规则编号 %d" % index, sample_size=7,
                                          evidence=[ids[0]]))
        lines = render(active_lessons(self.store), limit=5)
        self.assertEqual(len(lines), 5)
        self.assertIn("n=7", lines[0])

    # --------------------------------------------------------------------- wake

    def settled_trade(self, index):
        self.store.put("trade_result", "t%d" % index,
                       {"proposal_id": "t%d" % index, "symbol": "BTC-USDT-SWAP", "direction": "long",
                        "net_pnl": 1.0, "exit_reason": "tp2", "estimated": False,
                        "closed_at": "2026-09-14T00:00:00+00:00"}, immutable=True)

    def test_wake_is_silent_without_new_settled_evidence(self):
        result = wake(self.store, now=datetime.now(timezone.utc))
        self.assertFalse(result["wake"])
        self.assertIn("no new settled trade", result["reason"])
        self.assertIsNone(result["context"])

    def test_wake_fires_once_on_a_new_settled_trade_then_cools_down(self):
        self.settled_trade(1)
        now = datetime.now(timezone.utc)
        first = wake(self.store, now=now)
        self.assertTrue(first["wake"])
        self.assertEqual(first["context"]["settled_trades"], 1)
        # A second call in the same interval is silent...
        self.assertFalse(wake(self.store, now=now + timedelta(minutes=5))["wake"])
        # ... and the evidence arrives with the bundle, so the model needs no tools.
        self.assertIn("analytics", first["context"])
        self.assertIn("active_lessons", first["context"])

    def test_peek_is_read_only_so_a_monitor_does_not_consume_the_wake(self):
        """The monitor gates on `peek`; if it consumed the wake, the agent would
        then see `wake: false` and the evidence would never be reviewed."""
        self.settled_trade(1)
        now = datetime.now(timezone.utc)
        self.assertTrue(peek(self.store, now=now)["wake"])
        self.assertTrue(peek(self.store, now=now)["wake"])  # still true, twice
        self.assertTrue(wake(self.store, now=now)["wake"])  # the real wake still fires
        self.assertFalse(peek(self.store, now=now)["wake"])  # and now it is consumed

    def test_peek_reports_the_same_reason_as_wake_when_silent(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(peek(self.store, now=now)["reason"], wake(self.store, now=now)["reason"])

    def test_the_gate_accepts_both_a_datetime_and_an_epoch(self):
        """The monitor passes an epoch; the tests pass a datetime. Both must work."""
        self.settled_trade(1)
        epoch = datetime.now(timezone.utc).timestamp()
        self.assertTrue(peek(self.store, now=epoch)["wake"])
        self.assertTrue(peek(self.store, now=datetime.now(timezone.utc))["wake"])
        self.assertTrue(wake(self.store, now=epoch)["wake"])

    def test_a_bogus_clock_is_corruption_not_a_silent_allow(self):
        with self.assertRaises(MemoryCorruptError):
            peek(self.store, now="not-a-time")

    def test_wake_can_be_forced(self):
        result = wake(self.store, now=datetime.now(timezone.utc), force=True)
        self.assertTrue(result["wake"])

    def test_the_context_carries_the_shield_rules_to_the_author(self):
        value = context(self.store)
        self.assertEqual(value["min_sample_size"], MIN_SAMPLE_SIZE)
        self.assertTrue(value["red_lines"])
        self.assertEqual(value["ttl_days_range"], [MIN_TTL_DAYS, MAX_TTL_DAYS])

    def test_the_context_carries_the_deterministic_exit_mechanism(self):
        """The author must not have to infer *why* a position closed.

        A stop-out closes as `exchange_flat` with no strategy order, which reads
        like a forced reduction from the raw numbers alone; a first real lesson
        asserted a liquidation on exactly that ambiguity.
        """
        store = self.store
        now = datetime.now(timezone.utc).timestamp()
        execution = {"id": "e" * 32, "proposal_id": "p" * 32, "state": "closed",
                     "created_at": now - 3600, "closed_at": now - 60,
                     "exit_reason": "exchange_flat", "orders": [],
                     "proposal": {"symbol": "SOL-USDT-SWAP", "direction": "long"}}
        store.put("execution", execution["id"], execution)
        value = context(store)
        self.assertIn("evidence_catalog", value)
        self.assertIn("evidence_mechanism_counts", value)
        self.assertIn("evidence_note", value)
        entries = value["evidence_catalog"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["mechanism"], "exchange_native_stop")
        self.assertEqual(entries[0]["exit_reason"], "exchange_flat")
        # Counts are pre-computed so the author never aggregates by hand.
        self.assertEqual(value["evidence_mechanism_counts"], {"exchange_native_stop": 1})
        # The note must forbid the exact wrong claims that were produced.
        note = value["evidence_note"]
        self.assertIn("not a liquidation", note)
        self.assertIn("instead of counting the catalog yourself", note)


if __name__ == "__main__":
    unittest.main()
