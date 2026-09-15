"""Profit ratchet in replay: protects from the NEXT bar, never invents a path.

The ratchet (r20's three-stage profit ladder) is measured here before anyone can
ship it into live execution:

  stage 0: stop at the structural level (entry - 1R)
  stage 1: peak >= 0.8R -> stop to entry + the cost buffer    (breakeven)
  stage 2: peak >= 1.5R -> stop to entry + 0.6R               (locked profit)

Stage 1 is only "breakeven" if its buffer clears the round-trip cost, so the shipped
default is derived from the cost model (2 x taker + 2 x slippage = 0.0052) and
`validate_config` refuses anything narrower. A buffer below it books a guaranteed
loss on every stage-1 exit, which is a loss-taking stop wearing a breakeven label.

The property that makes the measurement honest is the intra-bar rule: a 1h candle
exposes only high/low/close, so a bar that runs to 1.6R and collapses to the
original stop inside itself CANNOT be claimed to have been saved by a stop raise
that same bar. The raise always uses the peak of PRIOR observations, which means
every measured benefit is a trade where protection was genuinely in place before
price came back. A ratchet that could "win" from same-bar knowledge would show a
fantasy edge.
"""
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import ratchet
from replay import _simulate

BASE = {"taker_fee_pct": .0005, "expected_slippage_pct": .0005, "expected_funding_pct": .0003, "slippage_pct": .002,
        "reduce_at_hours": 24, "close_at_hours": 48, "emergency_move_pct": .03}
RATCHET = {**BASE, "profit_ratchet": True}

# long entry 100, stop 90 -> 1R = 10; TP1 115 (1.5R), TP2 125 (2.5R)
CAND = {"direction": "long", "entry": 100.0, "stop": 90.0, "tp1": 115.0, "tp2": 125.0,
        "created_at": "2026-09-05T00:00:00+00:00"}
SHORT_CAND = {**CAND, "direction": "short", "stop": 110.0, "tp1": 85.0, "tp2": 75.0}


def bar(hour, open_, high, low, close):
    """One 1h candle plus the snapshot that observes it.

    `created_at` sits at the candle's CLOSE, because replay only sees candles that
    closed before the snapshot was taken: a snapshot stamped at the candle's open
    would hide that candle entirely.
    """
    open_at = dt.datetime(2026, 9, 5, 1, 0, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hour)
    close_at = open_at + dt.timedelta(hours=1)
    return {"created_at": close_at.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "price": float(close),
            "candles_1h": [[str(int(open_at.timestamp() * 1000)), str(open_), str(high),
                            str(low), str(close)]]}


class ProfitRatchetReplayTests(unittest.TestCase):
    def test_off_by_default_and_byte_identical_when_off(self):
        """Every existing challenger/evidence path keeps the old behaviour."""
        future = [bar(0, 100, 116, 101, 116), bar(1, 116, 116, 89, 95)]
        plain = _simulate(CAND, future, BASE)
        explicit = _simulate(CAND, future, {**BASE, "profit_ratchet": False})
        self.assertEqual(plain, explicit)
        self.assertEqual(plain["exit_reason"], "stop_loss")
        self.assertEqual(plain["exit_price"], 90.0)

    def test_same_bar_peak_and_collapse_is_not_rescued(self):
        """No intra-bar path may be invented: the raise uses prior observations."""
        r = _simulate(CAND, [bar(0, 100, 116, 89, 95)], RATCHET)
        self.assertEqual(r["exit_reason"], "stop_loss")
        self.assertEqual(r["exit_price"], 90.0)

    def test_prior_bar_lock_protects_the_next_bar(self):
        r = _simulate(CAND, [bar(0, 100, 116, 101, 116), bar(1, 116, 116, 89, 95)], RATCHET)
        self.assertEqual(r["exit_reason"], "ratchet_lock")
        # entry + 0.6R = 106: the collapse to 89 costs nothing the ladder already banked
        self.assertAlmostEqual(r["exit_price"], 106.0)
        baseline = _simulate(CAND, [bar(0, 100, 116, 101, 116), bar(1, 116, 116, 89, 95)], BASE)
        self.assertEqual(baseline["exit_price"], 90.0)
        self.assertGreater(r["net_pnl"], baseline["net_pnl"])

    def test_breakeven_stage_parks_at_entry_plus_buffer(self):
        r = _simulate(CAND, [bar(0, 100, 109, 101, 108), bar(1, 108, 108, 89, 92)], RATCHET)
        self.assertEqual(r["exit_reason"], "ratchet_breakeven")
        # Derived from the shipped default rather than hard-coded, so this cannot keep
        # passing while the default drifts below the cost line it must clear.
        self.assertAlmostEqual(r["exit_price"], 100.0 * (1 + ratchet.DEFAULTS["buffer_pct"]))
        self.assertGreaterEqual(
            ratchet.DEFAULTS["buffer_pct"],
            2 * BASE["taker_fee_pct"] + BASE["expected_slippage_pct"] + BASE["expected_funding_pct"])

    def test_a_trade_that_never_reaches_the_trigger_is_untouched(self):
        future = [bar(0, 100, 104, 99, 104), bar(1, 104, 104, 89, 89)]
        self.assertEqual(_simulate(CAND, future, RATCHET)["net_pnl"],
                         _simulate(CAND, future, BASE)["net_pnl"])

    def test_shorts_mirror_longs(self):
        future = [bar(0, 100, 99, 84, 84), bar(1, 84, 95, 84, 95)]
        # short 100, stop 110: peak 84 = +1.6R; the next bar rallies through the lock
        r = _simulate(SHORT_CAND, future, RATCHET)
        self.assertEqual(r["exit_reason"], "ratchet_lock")
        self.assertAlmostEqual(r["exit_price"], 94.0)  # entry - 0.6R

    def test_stop_only_ever_moves_toward_profit(self):
        """A non-monotone raise (e.g. lock below breakeven) must never widen."""
        candidate = {**CAND, "tp1": 115.0}
        one = _simulate(candidate, [bar(0, 100, 109, 108, 109), bar(1, 109, 109, 89, 90)], RATCHET)
        two = _simulate(candidate, [bar(0, 100, 116, 115, 116), bar(1, 116, 116, 89, 90)], RATCHET)
        # stage 2 (106) must never be lowered back to a stage-1 or original level
        self.assertGreaterEqual(two["exit_price"], one["exit_price"])


if __name__ == "__main__":
    unittest.main()
