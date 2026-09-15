"""Settlement must scale contract-denominated fills into quote currency (issue #23).

OKX reports `fillSz` in contracts. Multiplying a price difference by that number
only yields an amount when one contract equals one base unit, so results were
wrong by the contract value in both directions: BTC-USDT-SWAP (ctVal 0.01)
inflated a -0.0254U loss into -2.536U, XRP-USDT-SWAP (ctVal 100) shrank a
-0.2212U loss into -0.0022U, while SOL-USDT-SWAP (ctVal 1) happened to be exact.
The cases below use the real fills and contract values of that round.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from common import Store
from executor import Engine
from support import clear_env, restore_env

CONTRACT_VALUES = {"BTC-USDT-SWAP": "0.01", "XRP-USDT-SWAP": "100",
                   "SOL-USDT-SWAP": "1"}


class SettlementContractValueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "state").mkdir()
        self.saved_env = clear_env()
        self.addCleanup(restore_env, self.saved_env)
        os.environ["TRADING_MODE"] = "demo"
        self.config = {"version": 2, "mode": "demo", "symbols": sorted(CONTRACT_VALUES),
                       "max_leverage": 3, "max_risk_pct": .005,
                       "max_entry_deviation_pct": .005, "taker_fee_pct": .0005,
                       "expected_funding_pct": .0003, "allow_weak_signals": False,
                       "proposal_ttl_seconds": 900, "snapshot_ttl_seconds": 300}

    def tearDown(self):
        self.temp.cleanup()

    def _proposal(self, symbol, direction):
        return {"schema_version": 2, "proposal_id": "a" * 32, "snapshot_id": "b" * 32,
                "created_at": datetime.now(timezone.utc).isoformat(), "symbol": symbol,
                "direction": direction, "condition": "A", "signal_strength": "strong",
                "entry_price": 100.0, "stop_loss": 90.0, "tp1": 125.0, "tp2": 130.0,
                "leverage": 2, "risk_pct": .002, "supporting_evidence": ["x"],
                "counter_evidence": ["y"]}

    def _settle(self, proposal, entry, exit_, fee="-0.03", ct_mult="1",
                instruments=True, entry_at=1, funding_bills=()):
        class Exchange:
            def __init__(self, proposal, entry, exit_, fee, ct_mult, instruments, funding_bills):
                self.proposal, self.entry, self.exit = proposal, entry, exit_
                self.fee, self.ct_mult, self.with_instruments = fee, ct_mult, instruments
                self.funding_bills = list(funding_bills)

            def fills(self, symbol, since=None):
                side = "buy" if self.proposal["direction"] == "long" else "sell"
                other = "sell" if side == "buy" else "buy"
                return [{"clOrdId": "entry", "side": side, "fillSz": self.entry[0],
                         "fillPx": self.entry[1], "fee": self.fee},
                        {"clOrdId": "exit", "side": other, "fillSz": self.exit[0],
                         "fillPx": self.exit[1], "fee": self.fee}]

            def bills(self, symbol=None, limit=100):
                return list(self.funding_bills)

            def instruments(self):
                if not self.with_instruments:
                    raise RuntimeError("transport unavailable")
                return [{"instId": symbol, "ctVal": CONTRACT_VALUES[symbol],
                         "ctMult": self.ct_mult, "ctValCcy": symbol.split("-")[0]}
                        for symbol in CONTRACT_VALUES]

        store = Store(self.root)
        exchange = Exchange(proposal, entry, exit_, fee, ct_mult, instruments, funding_bills)
        execution = {"id": "c" * 32, "proposal_id": proposal["proposal_id"],
                     "proposal": proposal, "entry_id": "entry", "stop_id": "stop",
                     "orders": [{"client_id": "exit"}], "created_at": entry_at,
                     "entry_at": entry_at, "entry_price": float(entry[1]),
                     "account_equity": 130.0}
        result = Engine(store, exchange, self.config)._settle(execution)
        return store, result

    def test_btc_contract_value_stops_hundredfold_inflation(self):
        proposal = self._proposal("BTC-USDT-SWAP", "short")
        store, result = self._settle(proposal, ("0.04", "79124"), ("0.04", "79187.4"))
        # Raw price difference is -2.536; one contract is 0.01 BTC, so -0.0254.
        self.assertAlmostEqual(result["gross_pnl"], -0.02536, places=9)
        self.assertAlmostEqual(result["ct_val"], 0.01)
        self.assertFalse(result["ct_val_assumed"])
        self.assertEqual(result["qty_unit"], "contract")
        self.assertEqual(result["settlement_status"], "complete")
        self.assertAlmostEqual(result["net_pnl"], -0.08536, places=9)
        store.close()

    def test_xrp_contract_value_stops_hundredfold_deflation(self):
        proposal = self._proposal("XRP-USDT-SWAP", "long")
        store, result = self._settle(proposal, ("0.14", "1.4188"), ("0.14", "1.4030"))
        self.assertAlmostEqual(result["gross_pnl"], -0.2212, places=9)
        self.assertAlmostEqual(result["ct_val"], 100.0)
        store.close()

    def test_unit_contract_value_matches_legacy_arithmetic(self):
        proposal = self._proposal("SOL-USDT-SWAP", "long")
        store, result = self._settle(proposal, ("0.24", "103.07"), ("0.24", "102.22"))
        self.assertAlmostEqual(result["gross_pnl"], -0.204, places=9)
        self.assertAlmostEqual(result["ct_val"], 1.0)
        store.close()

    def test_contract_multiplier_is_applied(self):
        proposal = self._proposal("BTC-USDT-SWAP", "long")
        store, result = self._settle(proposal, ("1", "100"), ("1", "110"), ct_mult="10")
        # 10 price points x 1 contract x (0.01 x 10) base units per contract.
        self.assertAlmostEqual(result["gross_pnl"], 1.0, places=9)
        store.close()

    def test_unresolvable_contract_value_is_recorded_not_guessed(self):
        proposal = self._proposal("BTC-USDT-SWAP", "long")
        store, result = self._settle(proposal, ("1", "100"), ("1", "110"),
                                     instruments=False)
        # Falls back to one base unit per contract, but says so: an unverifiable
        # multiplier must never look like a verified one.
        self.assertAlmostEqual(result["gross_pnl"], 10.0, places=9)
        self.assertTrue(result["ct_val_assumed"])
        warnings = store.events("settlement_warning")
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["payload"]["symbol"], "BTC-USDT-SWAP")
        self.assertIn("assumed", warnings[0]["payload"]["impact"])
        store.close()

    def test_schema_version_marks_scaled_results(self):
        proposal = self._proposal("BTC-USDT-SWAP", "long")
        store, result = self._settle(proposal, ("1", "100"), ("1", "110"))
        self.assertEqual(result["schema_version"], 3)
        store.close()

    def test_funding_only_counts_bills_inside_the_position_window(self):
        proposal = self._proposal("BTC-USDT-SWAP", "short")
        entry = 1788800000  # 2026-09-07T19:13:20Z
        store, result = self._settle(
            proposal, ("0.04", "79124"), ("0.04", "79187.4"),
            entry_at=entry,
            funding_bills=[
                # An unrelated position closed two days earlier: same symbol, outside
                # this position's lifetime. Summing "the newest bills for the symbol"
                # absorbed this (-0.0182 USDT) into the trade (issue #25).
                {"ts": str((entry - 2 * 86400) * 1000), "type": "8", "pnl": "-0.018161"},
                {"ts": str((entry + 60) * 1000), "type": "8", "pnl": "-0.0005"},
                # A funding bill that is not a funding bill at all.
                {"ts": str((entry + 90) * 1000), "type": "2", "pnl": "-9.9"},
            ])
        self.assertAlmostEqual(result["funding"], -0.0005, places=9)
        self.assertAlmostEqual(result["net_pnl"], -0.02536 - 0.06 - 0.0005, places=9)
        store.close()


if __name__ == "__main__":
    unittest.main()
