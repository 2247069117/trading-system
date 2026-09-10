"""The one-off repair must scale stored PnL by the contract value and stay idempotent."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from settlement_repair import contract_values, corrected_record, funding_within


class SettlementRepairTests(unittest.TestCase):
    def _btc_result(self, **overrides):
        result = {"schema_version": 2, "proposal_id": "a" * 32, "execution_id": "c" * 32,
                  "symbol": "BTC-USDT-SWAP", "direction": "short", "gross_pnl": -2.536,
                  "fees": -0.0317, "funding": -0.0182, "net_pnl": -2.5859,
                  "net_pnl_pct": -0.0197, "estimated": False}
        result.update(overrides)
        return result

    def test_scales_stored_pnl_by_contract_value(self):
        record = corrected_record(self._btc_result(), 0.01, 131.03, "2026-09-10T00:00:00Z")
        self.assertAlmostEqual(record["gross_pnl"], -0.02536, places=9)
        self.assertAlmostEqual(record["net_pnl"], -0.07526, places=8)
        self.assertAlmostEqual(record["net_pnl_pct"], -0.07526 / 131.03, places=9)
        self.assertEqual(record["schema_version"], 3)
        self.assertEqual(record["ct_val"], 0.01)
        self.assertEqual(record["qty_unit"], "contract")
        self.assertEqual(record["correction"]["original_gross_pnl"], -2.536)
        self.assertEqual(record["correction"]["scaled_by"], 0.01)

    def test_xrp_inflation_matches_exchange_bill(self):
        result = self._btc_result(symbol="XRP-USDT-SWAP", gross_pnl=-0.002212,
                                  fees=-0.0198, funding=0.0, net_pnl=-0.0220)
        record = corrected_record(result, 100.0, 130.74, "2026-09-10T00:00:00Z")
        self.assertAlmostEqual(record["gross_pnl"], -0.2212, places=9)
        self.assertAlmostEqual(record["net_pnl"], -0.2410, places=9)

    def test_repair_is_idempotent(self):
        once = corrected_record(self._btc_result(), 0.01, 131.03, "first")
        self.assertIsNone(corrected_record(once, 0.01, 131.03, "second"))

    def test_equity_delta_estimates_are_untouched(self):
        estimate = self._btc_result(schema_version=2, gross_pnl=-0.5, net_pnl=-0.5,
                                    settlement_status="estimated_equity_delta",
                                    estimated=True)
        self.assertIsNone(corrected_record(estimate, 0.01, 131.03, "now"))

    def test_contract_values_skips_unusable_instruments(self):
        class Exchange:
            def instruments(self):
                return [{"instId": "XRP-USDT-SWAP", "ctVal": "100", "ctMult": "1"},
                        {"instId": "SOL-USDT-SWAP", "ctVal": "1", "ctMult": "1"},
                        {"instId": "ETH-USDT-260925", "ctVal": "0.1", "ctMult": "10"},
                        {"instId": "BROKEN", "ctVal": "0"}]

        self.assertEqual(contract_values(Exchange()),
                         {"XRP-USDT-SWAP": 100.0, "SOL-USDT-SWAP": 1.0,
                          "ETH-USDT-260925": 1.0})


    def test_funding_only_repair_updates_an_already_scaled_record(self):
        once = corrected_record(self._btc_result(), 0.01, 131.03, "first")
        repaired = corrected_record(once, 0.01, 131.03, "second", funding=0.0)
        self.assertIsNotNone(repaired)
        assert repaired is not None
        self.assertAlmostEqual(repaired["funding"], 0.0, places=9)
        self.assertAlmostEqual(repaired["net_pnl"], -0.02536 - 0.0317, places=8)
        # The contract-value context survives a later funding-only pass.
        self.assertAlmostEqual(repaired["correction"]["original_gross_pnl"], -2.536, places=9)
        self.assertEqual(repaired["correction"]["funding"]["before"], -0.0182)

    def test_funding_within_only_counts_bills_inside_the_window(self):
        class Exchange:
            def bills(self, symbol=None, limit=100):
                return [{"ts": "1000", "type": "8", "pnl": "-9"},
                        {"ts": "5000", "type": "8", "pnl": "-0.5"},
                        {"ts": "6000", "type": "2", "pnl": "-7"},
                        {"ts": "9000", "type": "8", "pnl": "-3"}]

        self.assertAlmostEqual(funding_within(Exchange(), "BTC-USDT-SWAP", 4000, 8000),
                               -0.5, places=9)


if __name__ == "__main__":
    unittest.main()
