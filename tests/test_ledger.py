"""The ledger check must see what the exchange sees, and stay quiet otherwise."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from common import Store
from ledger import check, epoch_ms, exchange_totals, local_totals, set_anchor, window_start

NOW = epoch_ms("2026-09-10T00:00:00+00:00")


class Rows:
    """Exchange stub: the bills endpoint returns the newest page, unfiltered."""

    def __init__(self, rows):
        self.rows = rows

    def bills(self, symbol=None, limit=100):
        return self.rows[:limit]


def trade(ts, pnl, fee="0"):
    return {"ts": str(ts), "type": "2", "pnl": str(pnl), "fee": str(fee)}


def funding(ts, pnl):
    return {"ts": str(ts), "type": "8", "pnl": str(pnl), "balChg": "0"}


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

    def test_a_full_page_that_does_not_reach_the_window_start_is_flagged(self):
        rows = Rows([trade(5000 + index, -1) for index in range(100)])
        totals = exchange_totals(rows, since_ms=1000, page_limit=100)
        self.assertTrue(totals["truncated"])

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

    def test_window_start_prefers_the_later_of_anchor_and_rolling_window(self):
        self.assertEqual(window_start(self.store, now_ms=NOW), epoch_ms("2026-09-06T00:00:00+00:00"))
        self.assertEqual(window_start(self.store, now_ms=NOW, since="2026-01-01T00:00:00+00:00"),
                         NOW - 7 * 86400_000)
        anchor = set_anchor(self.store, "2026-09-08T00:00:00+00:00")
        self.assertEqual(epoch_ms(anchor["since"]), epoch_ms("2026-09-08T00:00:00+00:00"))
        self.assertEqual(window_start(self.store, now_ms=NOW), epoch_ms("2026-09-08T00:00:00+00:00"))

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

    def test_an_incomplete_page_reports_unknown_instead_of_guessing(self):
        self.store.put("trade_result", "a" * 32,
                       {"closed_at": "2026-09-09T19:50:00+00:00", "net_pnl": -0.5})
        report = check(self.store, Rows([trade(NOW - 60_000, -0.5)] * 100), {}, now_ms=NOW)
        self.assertEqual(report["severity"], "unknown")
        self.assertEqual(self.store.events("alert"), [])


if __name__ == "__main__":
    unittest.main()
