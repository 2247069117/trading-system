"""The ledger check must see what the exchange sees, and stay quiet otherwise."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from common import Store
from ledger import (bills_covering, check, epoch_ms, exchange_totals, local_totals,
                    set_anchor, window_start)

NOW = epoch_ms("2026-09-10T00:00:00+00:00")


class Rows:
    """Exchange stub: the bills endpoint returns the newest page, unfiltered.

    `after` pages into the past by billId, exactly as the live endpoint does.
    """

    def __init__(self, rows):
        self.rows = rows
        self.pages = 0

    def bills(self, symbol=None, limit=100, after=None):
        self.pages += 1
        rows = self.rows if after is None else [r for r in self.rows if int(r.get("billId") or 0) < int(after)]
        return rows[:limit]


def trade(ts, pnl, fee="0"):
    return {"ts": str(ts), "type": "2", "pnl": str(pnl), "fee": str(fee), "billId": str(ts)}


def funding(ts, pnl):
    return {"ts": str(ts), "type": "8", "pnl": str(pnl), "balChg": "0", "billId": str(ts)}


def swap_trade(ts, pnl, fee="0", symbol="SOL-USDT-SWAP"):
    return {"ts": str(ts), "type": "2", "pnl": str(pnl), "fee": str(fee),
            "instId": symbol, "billId": str(ts)}


def swap_funding(ts, pnl, symbol="SOL-USDT-SWAP"):
    return {"ts": str(ts), "type": "8", "pnl": str(pnl), "balChg": "0",
            "instId": symbol, "billId": str(ts)}


def execution(state, entry_at, symbol="SOL-USDT-SWAP"):
    return {"state": state, "entry_at": entry_at, "proposal": {"symbol": symbol}}


class LedgerCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.store = Store(self.root)
        # The comparison anchor lives in the store; config is deliberately untouched,
        # because its digest is the strategy's policy_hash.
        self.store.put("ledger", "since", {"since": "2026-09-06T00:00:00+00:00"})

    def tearDown(self):
        self.store.close()

    def test_exchange_totals_add_pnl_fees_and_funding(self):
        rows = Rows([trade(2000, -0.22, "-0.0098"), funding(1500, "-0.0016"),
                     funding(900, "-9")])
        totals = exchange_totals(rows, since_ms=1000)
        self.assertEqual(totals["bills"], 1)
        self.assertAlmostEqual(totals["total"], -0.22 - 0.0098 - 0.0016, places=9)
        self.assertFalse(totals["truncated"])

    def test_a_page_budget_that_does_not_reach_the_window_start_is_flagged(self):
        rows = Rows([trade(5000 + index, -1) for index in range(100)])
        totals = exchange_totals(rows, since_ms=1000, page_limit=100, max_pages=1)
        self.assertTrue(totals["truncated"])

    def test_a_full_page_that_still_covers_the_window_is_not_flagged(self):
        rows = Rows([trade(2000 + index, -1) for index in range(100)])
        totals = exchange_totals(rows, since_ms=1000, page_limit=100)
        self.assertFalse(totals["truncated"])

    def test_local_totals_skip_estimates_and_trades_outside_the_window(self):
        since = epoch_ms("2026-09-06T00:00:00+00:00")
        self.store.put("trade_result", "b" * 32,
                       {"closed_at": "2026-09-09T19:50:00+00:00", "net_pnl": -0.2, "estimated": True})
        self.store.put("trade_result", "c" * 32,
                       {"closed_at": "2026-09-08T00:00:00+00:00", "net_pnl": -0.3})
        self.store.put("trade_result", "d" * 32,
                       {"closed_at": "2026-08-01T00:00:00+00:00", "net_pnl": -9.0})
        totals = local_totals(self.store, since)
        self.assertEqual(totals["trades"], 1)
        self.assertAlmostEqual(totals["total"], -0.3, places=9)

    def test_the_book_anchor_wins_over_the_rolling_window(self):
        self.assertEqual(window_start(self.store, now_ms=NOW), epoch_ms("2026-09-06T00:00:00+00:00"))
        # An explicit start is where the comparison begins, not a floor under a cut.
        self.assertEqual(window_start(self.store, now_ms=NOW, since="2026-01-01T00:00:00+00:00"),
                         epoch_ms("2026-01-01T00:00:00+00:00"))
        anchor = set_anchor(self.store, "2026-09-08T00:00:00+00:00")
        self.assertEqual(epoch_ms(anchor["since"]), epoch_ms("2026-09-08T00:00:00+00:00"))
        self.assertEqual(window_start(self.store, now_ms=NOW), epoch_ms("2026-09-08T00:00:00+00:00"))

    def test_without_an_anchor_the_rolling_window_still_applies(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "state").mkdir()
            store = Store(Path(temp))
            self.addCleanup(store.close)
            self.assertEqual(window_start(store, now_ms=NOW), NOW - 7 * 86400_000)

    def test_a_rolling_cut_inside_the_book_is_not_drift(self):
        """2026-09-13: the 7-day cut dropped the entry bill of a booked trade."""
        late = epoch_ms("2026-09-13T13:00:00+00:00")
        entry = epoch_ms("2026-09-06T07:17:57+00:00")   # the entry fee bill
        close = epoch_ms("2026-09-09T07:00:00+00:00")   # the trade the book still counts
        self.assertLess(entry, late - 7 * 86400_000)
        self.assertGreaterEqual(close, late - 7 * 86400_000)
        self.store.put("trade_result", "a" * 32,
                       {"closed_at": "2026-09-09T07:00:00+00:00", "net_pnl": -0.06})
        rows = Rows([trade(entry, 0, "-0.0084"), trade(close, -0.05, "-0.0016")])
        report = check(self.store, rows, {}, now_ms=late)
        self.assertEqual(report["since_ms"], epoch_ms("2026-09-06T00:00:00+00:00"))
        self.assertEqual(report["severity"], "ok")
        self.assertAlmostEqual(report["drift"], 0.0, places=9)

    def test_an_open_execution_is_excluded_from_both_sides(self):
        """A live position is billed but not booked, so its bills are not drift."""
        self.store.put("execution", "e" * 32,
                       execution("active", epoch_ms("2026-09-09T10:00:00+00:00") / 1000))
        rows = Rows([swap_trade(epoch_ms("2026-09-09T09:59:55+00:00"), 0, "-0.0015"),
                     swap_funding(epoch_ms("2026-09-09T16:00:00+00:00"), "0.0006")])
        report = check(self.store, rows, {}, now_ms=NOW)
        self.assertEqual(report["unsettled"]["executions"], 1)
        self.assertAlmostEqual(report["unsettled"]["total"], -0.0009, places=9)
        self.assertAlmostEqual(report["drift"], 0.0, places=9)
        self.assertEqual(report["severity"], "ok")
        self.assertEqual(self.store.events("alert"), [])

    def test_a_settled_execution_is_counted_on_both_sides(self):
        self.store.put("execution", "e" * 32,
                       execution("closed", epoch_ms("2026-09-09T10:00:00+00:00") / 1000))
        self.store.put("trade_result", "b" * 32,
                       {"closed_at": "2026-09-09T12:00:00+00:00", "net_pnl": -0.0009})
        rows = Rows([swap_trade(epoch_ms("2026-09-09T09:59:55+00:00"), 0, "-0.0015"),
                     swap_funding(epoch_ms("2026-09-09T16:00:00+00:00"), "0.0006")])
        report = check(self.store, rows, {}, now_ms=NOW)
        self.assertEqual(report["unsettled"]["executions"], 0)
        self.assertAlmostEqual(report["drift"], 0.0, places=9)

    def test_another_symbol_is_not_attributed_to_an_open_execution(self):
        self.store.put("execution", "e" * 32,
                       execution("active", epoch_ms("2026-09-09T10:00:00+00:00") / 1000))
        rows = Rows([swap_trade(epoch_ms("2026-09-09T10:00:05+00:00"), -0.3, "0", symbol="ETH-USDT-SWAP")])
        report = check(self.store, rows, {}, now_ms=NOW)
        self.assertAlmostEqual(report["unsettled"]["total"], 0.0, places=9)
        self.assertEqual(report["severity"], "critical")  # −0.3 is 30x the tolerance
        self.assertAlmostEqual(report["drift"], -0.3, places=9)

    def test_within_tolerance_is_quiet_and_drift_alerts(self):
        self.store.put("trade_result", "a" * 32,
                       {"closed_at": "2026-09-09T19:50:00+00:00", "net_pnl": -0.5})
        within = check(self.store, Rows([trade(NOW - 60_000, -0.505)]), {}, now_ms=NOW)
        self.assertEqual(within["severity"], "ok")
        self.assertTrue(within["ok"])
        self.assertEqual(self.store.events("alert"), [])

        beyond = check(self.store, Rows([trade(NOW - 60_000, -0.53)]), {}, now_ms=NOW)
        self.assertEqual(beyond["severity"], "warning")
        self.assertFalse(beyond["ok"])
        alerts = self.store.events("alert")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["payload"]["code"], "ledger_drift")

    def test_drift_ten_times_over_tolerance_is_critical(self):
        self.store.put("trade_result", "a" * 32,
                       {"closed_at": "2026-09-09T19:50:00+00:00", "net_pnl": -0.5})
        report = check(self.store, Rows([trade(NOW - 60_000, -0.75)]), {}, now_ms=NOW)
        self.assertEqual(report["severity"], "critical")
        self.assertAlmostEqual(report["drift"], -0.25, places=9)

    def test_an_incomplete_window_reports_unknown_instead_of_guessing(self):
        self.store.put("trade_result", "a" * 32,
                       {"closed_at": "2026-09-09T19:50:00+00:00", "net_pnl": -0.5})
        rows = Rows([trade(NOW - index * 60_000, -0.5) for index in range(250)])
        report = check(self.store, rows, {}, now_ms=NOW, page_limit=100, max_pages=2)
        self.assertEqual(report["severity"], "unknown")
        self.assertEqual(self.store.events("alert"), [])

    def test_the_window_pages_back_until_the_start_is_covered(self):
        rows = Rows([trade(NOW - index * 60_000, -0.01, "-0.001") for index in range(150)])
        totals = exchange_totals(rows, since_ms=NOW - 145 * 60_000)
        self.assertFalse(totals["truncated"])
        self.assertEqual(totals["bills"], 146)  # the rows at or after the window start

    def test_running_out_of_pages_is_truncated_not_healthy(self):
        rows = Rows([trade(NOW - index * 60_000, -0.01) for index in range(250)])
        page = bills_covering(rows, since_ms=NOW - 240 * 60_000, page_limit=100, max_pages=2)
        self.assertTrue(page["truncated"])

    def test_an_empty_page_means_history_ends_and_the_window_is_covered(self):
        rows = Rows([trade(NOW - 60_000, -0.01, "-0.001")])
        page = bills_covering(rows, since_ms=NOW - 30 * 86400_000)
        self.assertFalse(page["truncated"])
        self.assertEqual(len(page["rows"]), 1)


if __name__ == "__main__":
    unittest.main()
