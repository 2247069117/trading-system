"""A transport-lock collision during review must fail the proposal, not k​i​l​l it.

Issue #26: `Supervisor.review()` set the record to `preparing`, released the lock
to collect evidence, and then re-acquired it at supervisor.py:321 *outside* the
evidence try/except. Because `state_lock` is a non-reentrant, non-blocking
`flock`, a concurrent tick there raised `StateLockBusy`, the verifier process
died with a traceback, and the record stayed in `preparing`. The Verifier monitor
only surfaces `pending` proposals, so nothing retried it: the signal expired
unused at its TTL, and while it sat in `preparing` it also counted as a cooldown
source, blocking a fresh proposal for the same symbol and direction.

On 2026-09-10 a gate-ok DOGE proposal (RR 2.76) was dropped exactly this way.

The fix does two things: the review's second critical section retries a transient
collision, and a collision that survives the retries rejects the record as
`review_lock_busy` instead of leaving it stuck in `preparing`.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import StateLockBusy, Store, state_lock
from support import base_config, clear_env, restore_env
from supervisor import REVIEW_LOCK_ATTEMPTS, Supervisor

GATE_OK = {"ok": True, "errors": [], "calculated_rr": 2.7}


class ReviewLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.config = base_config(proposal_ttl_seconds=900, review_timeout_seconds=180,
                                  snapshot_ttl_seconds=300, cooldown_seconds=1800)

    def review_only(self):
        """A Supervisor with only the pieces `review()` touches."""
        supervisor = object.__new__(Supervisor)
        supervisor.store = self.store
        supervisor.config = self.config
        return supervisor

    def live_proposal(self, proposal_id="a" * 32):
        self.store.put("proposal", proposal_id, {
            "state": "pending", "hash": "h" * 64, "policy_hash": "p" * 64,
            "submitted_at": 0.0, "regime": {"label": "choppy"},
            "proposal": {"schema_version": 2, "proposal_id": proposal_id, "snapshot_id": "b" * 32,
                         "created_at": datetime.now(timezone.utc).isoformat(),
                         "symbol": "DOGE-USDT-SWAP",
                         "direction": "long", "condition": "A", "signal_strength": "medium",
                         "entry_price": 0.2, "stop_loss": 0.19, "tp1": 0.23, "tp2": 0.25,
                         "leverage": 2, "risk_pct": .002, "supporting_evidence": ["x"],
                         "counter_evidence": ["y"]},
        })
        return proposal_id

    def collision_on_second_lock(self, root, attempts=1, delay=1.0):
        """Free while the record is claimed, then contended for the transition.

        This mirrors the production sequence: `review()` acquires the lock to set
        `preparing`, releases it while `seal_snapshot()` collects evidence, and
        only then re-acquires it. The defect is in that second acquisition.
        """
        self.seen.append(attempts)
        if len(self.seen) == 1:
            return state_lock(root, attempts=attempts, delay=delay)
        raise StateLockBusy("runtime state lock is busy")

    def test_second_lock_collision_rejects_the_record_instead_of_stranding_it(self):
        pid = self.live_proposal()
        supervisor = self.review_only()
        supervisor.seal_snapshot = lambda symbol: {"snapshot_id": "c" * 32, "price": 0.2,
                                                   "symbol": symbol}
        self.seen = []
        with patch("supervisor.state_lock", self.collision_on_second_lock):
            with patch("supervisor.evaluate", return_value=GATE_OK):
                with self.assertRaisesRegex(ValueError, "review_lock_busy"):
                    supervisor.review(pid)

        record = self.store.get("proposal", pid)
        self.assertIsNotNone(record)
        # The defect's signature was a record stranded in `preparing`; it must now
        # be a terminal rejection that names the cause and is visible as resolved.
        self.assertEqual(record["state"], "rejected")
        self.assertEqual(record["rejection"], "review_lock_busy")
        self.assertNotIn(record["state"], ("preparing", "pending", "reviewing"))
        events = [e["payload"] for e in self.store.events("review_lock_busy")]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["proposal_id"], pid)
        self.assertEqual(events[0]["symbol"], "DOGE-USDT-SWAP")
        # A rejected record does not consume the symbol/direction cooldown.
        self.assertFalse(Supervisor._cooldown_source(record))

    def test_reviewed_record_reaches_reviewing_when_the_lock_is_free(self):
        # Control: without contention the review reaches `reviewing` as before.
        pid = self.live_proposal()
        supervisor = self.review_only()
        supervisor.seal_snapshot = lambda symbol: {"snapshot_id": "c" * 32, "price": 0.2,
                                                   "symbol": symbol}
        with patch("supervisor.evaluate", return_value=GATE_OK):
            result = supervisor.review(pid)
        record = self.store.get("proposal", pid)
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "reviewing")
        self.assertEqual(result["review_id"], record["review_id"])

    def test_both_critical_sections_ask_for_the_bounded_retry_budget(self):
        pid = self.live_proposal()
        supervisor = self.review_only()
        supervisor.seal_snapshot = lambda symbol: {"snapshot_id": "c" * 32, "price": 0.2,
                                                   "symbol": symbol}
        acquisitions = []

        def counting_lock(root, attempts=1, delay=1.0):
            acquisitions.append(attempts)
            return state_lock(root, attempts=1, delay=0.01)

        with patch("supervisor.state_lock", counting_lock):
            with patch("supervisor.evaluate", return_value=GATE_OK):
                supervisor.review(pid)
        self.assertEqual(acquisitions, [REVIEW_LOCK_ATTEMPTS, REVIEW_LOCK_ATTEMPTS])
        self.assertEqual(REVIEW_LOCK_ATTEMPTS, 5)

    def test_a_transient_collision_is_retried_and_the_review_goes_through(self):
        """The retry must recover a short overlap, not merely fail closed.

        A concurrent `tick` holds the runtime lock for far less than a second, so
        the retry budget (5 attempts, delay growing linearly) is sized to outlast
        it. This runs the real `state_lock` loop with a shortened delay while a
        second thread holds the lock briefly, so a recovered collision is proven
        rather than assumed.
        """
        import threading
        import time as time_module

        pid = self.live_proposal()
        supervisor = self.review_only()
        holder_done = threading.Event()

        def start_contention(symbol):
            # Contention appears exactly where production has it: after the
            # record is claimed and while evidence is being collected.
            holder = threading.Thread(target=self._hold_briefly, args=(holder_done,), daemon=True)
            holder.start()
            time_module.sleep(0.05)  # let the holder take the lock first
            return {"snapshot_id": "c" * 32, "price": 0.2, "symbol": symbol}
        supervisor.seal_snapshot = start_contention

        with patch("supervisor.REVIEW_LOCK_RETRY_DELAY", 0.05):
            with patch("supervisor.evaluate", return_value=GATE_OK):
                result = supervisor.review(pid)
        record = self.store.get("proposal", pid)
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "reviewing")
        self.assertEqual(result["review_id"], record["review_id"])

    def _hold_briefly(self, done):
        """Hold the runtime lock for a short overlap, then release it."""
        import time as time_module

        with state_lock(self.root):
            time_module.sleep(0.1)
        done.set()

    def test_state_lock_retries_then_gives_up_with_state_lock_busy(self):
        with state_lock(self.root):
            with self.assertRaises(StateLockBusy):
                with state_lock(self.root, attempts=2, delay=0.01):
                    pass

    def test_state_lock_default_single_attempt_is_still_non_blocking(self):
        # Every other caller must keep the original fail-fast semantics.
        with state_lock(self.root):
            with self.assertRaises(StateLockBusy):
                with state_lock(self.root):
                    pass


if __name__ == "__main__":
    unittest.main()
