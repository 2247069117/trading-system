"""The Strategist's only evidence base must be able to show WHICH template loses.

`analytics.summarize` is what `strategist.context` hands the waking model. It grouped by
(symbol, direction, strategy_hash) only, so template B losing 114 of 115 `strong`
candidates was invisible: no amount of model capability can propose a fix for a loss the
report never displays. These tests pin the two dimensions that fix that, and the unit
separation that keeps the new rollup from summing incomparable numbers.

Three specific defects this covers, each of which occurred while writing it:

  * joining `trade_result.proposal_id` against `execution.id` instead of
    `execution.proposal_id`, which silently produced `condition: None` for every trade;
  * a template rollup that mixed model-6 R with pre-model-6 price moves into one `mixed`
    total - the exact defect the unit split exists for;
  * resolving the regime from the wrong record, when the label must be recovered from the
    sealed regime event stream because it is not stored on the settlement at all.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store                                    # noqa: E402
from analytics import summarize                             # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.store = Store(self.root)

    def tearDown(self):
        self.store.close()
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)

    def regime(self, label, at):
        """Insert a sealed regime event with a CHOSEN timestamp.

        `store.event()` stamps `utcnow()` itself and ignores any timestamp in the payload,
        so a fixture that passes one silently records "now" and every lookup for a past
        moment reads as uncovered.
        """
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO events(at,kind,payload) VALUES (?,?,?)",
                (at, "regime", json.dumps({"label": label, "created_at": at})))

    def trade(self, proposal_id, symbol, direction, net_pnl, closed_at, condition=None):
        """A settled trade plus the execution that carries its entry template."""
        self.store.put("trade_result", proposal_id,
                       {"schema_version": 2, "proposal_id": proposal_id, "symbol": symbol,
                        "direction": direction, "net_pnl": net_pnl, "closed_at": closed_at,
                        "strategy_hash": "a" * 64, "exit_reason": "stop_loss"})
        self.store.put("execution", "exec-" + proposal_id,
                       {"id": "exec-" + proposal_id, "proposal_id": proposal_id,
                        "state": "closed", "proposal": {"condition": condition}})

    def shadow(self, index, condition, net_pnl, unit, model="execution-model-6"):
        self.store.put("shadow_result", "s%d" % index,
                       {"schema_version": 2, "shadow_id": "s%d" % index, "condition": condition,
                        "net_pnl": net_pnl, "unit": unit, "simulation_version": model,
                        "symbol": "BTC-USDT-SWAP", "direction": "long", "strategy_hash": "a" * 64},
                       immutable=True)


class ConditionAndRegimeTests(Base):
    def test_a_live_trade_carries_its_entry_template(self):
        """The join is on proposal_id; using execution.id yields None for every trade."""
        self.trade("p1", "BTC-USDT-SWAP", "long", -1.0, "2026-09-10T00:00:00+00:00",
                   condition="B")
        row = summarize(self.store)["groups"][0]
        self.assertEqual(row["condition"], "B")

    def test_a_live_trade_carries_the_regime_in_force_when_it_closed(self):
        self.regime("trending", "2026-09-09T00:00:00+00:00")
        self.regime("choppy", "2026-09-10T00:00:00+00:00")
        self.trade("p1", "BTC-USDT-SWAP", "long", -1.0, "2026-09-10T12:00:00+00:00",
                   condition="A")
        row = summarize(self.store)["groups"][0]
        self.assertEqual(row["regime"], "choppy",
                         "the label in force is the most recent one at or before the close")

    def test_a_trade_before_any_regime_record_reports_unknown_not_a_guess(self):
        self.regime("choppy", "2026-09-10T00:00:00+00:00")
        self.trade("p1", "BTC-USDT-SWAP", "long", -1.0, "2026-09-09T00:00:00+00:00",
                   condition="A")
        row = summarize(self.store)["groups"][0]
        self.assertIsNone(row["regime"],
                          "an uncovered moment must read as unknown, not as the nearest label")

    def test_trades_split_by_condition_and_regime(self):
        self.regime("choppy", "2026-09-09T00:00:00+00:00")
        self.trade("p1", "BTC-USDT-SWAP", "long", -1.0, "2026-09-10T00:00:00+00:00", condition="B")
        self.trade("p2", "BTC-USDT-SWAP", "long", +2.0, "2026-09-10T01:00:00+00:00", condition="C")
        rows = summarize(self.store)["groups"]
        self.assertEqual([row["condition"] for row in rows], ["B", "C"],
                         "two templates are two rows, not one averaged row")


class TemplateRollupTests(Base):
    def test_the_rollup_groups_by_template(self):
        for index, pnl in enumerate((-1.0, -1.0, +3.0)):
            self.shadow(index, "B", pnl, "R")
        self.shadow(9, "C", +2.0, "R")
        rows = {row["condition"]: row for row in summarize(self.store)["template_groups"]}
        self.assertEqual(rows["B"]["trades"], 3)
        self.assertAlmostEqual(rows["B"]["avg_net_pnl"], 1.0 / 3)
        self.assertEqual(rows["C"]["trades"], 1)

    def test_the_rollup_never_mixes_units(self):
        """R and pre-model-6 price moves are not addable; they must be separate rows."""
        self.shadow(0, "A", +1.0, "R")
        self.shadow(1, "A", +50.0, None, model="execution-model-4")
        rows = [row for row in summarize(self.store)["template_groups"] if row["condition"] == "A"]
        self.assertEqual(len(rows), 2, "one row per (template, unit): %r" % rows)
        by_unit = {row["unit"]: row for row in rows}
        self.assertIn("R", by_unit)
        self.assertIn("price-move (pre-model-6)", by_unit)
        self.assertAlmostEqual(by_unit["R"]["net_pnl"], 1.0)
        self.assertAlmostEqual(by_unit["price-move (pre-model-6)"]["net_pnl"], 50.0)

    def test_the_rollup_reports_profit_factor_per_template(self):
        self.shadow(0, "B", -1.0, "R")
        self.shadow(1, "B", -1.0, "R")
        self.shadow(2, "B", +0.5, "R")
        row = [r for r in summarize(self.store)["template_groups"] if r["condition"] == "B"][0]
        self.assertAlmostEqual(row["profit_factor"], 0.25)

    def test_a_condition_less_record_does_not_create_a_null_row(self):
        self.shadow(0, None, +1.0, "R")
        self.assertEqual(summarize(self.store)["template_groups"], [])


if __name__ == "__main__":
    unittest.main()
