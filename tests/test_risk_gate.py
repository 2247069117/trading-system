import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from schema import calculate_rr
from risk_gate import evaluate

class RiskGateTests(unittest.TestCase):
    def proposal(self, direction):
        return {"schema_version":2,"proposal_id":"a"*32,"snapshot_id":"b"*32,"created_at":"2026-09-05T00:00:00Z","symbol":"BTC-USDT-SWAP","direction":direction,"condition":"A","signal_strength":"strong","entry_price":100.0,"stop_loss":90.0 if direction=="long" else 110.0,"tp1":120.0 if direction=="long" else 80.0,"tp2":130.0 if direction=="long" else 70.0,"leverage":2,"risk_pct":0.002,"supporting_evidence":["x"],"counter_evidence":["y"]}

    def test_long_and_short_rr(self):
        self.assertAlmostEqual(calculate_rr(self.proposal("long")), 2.0)
        self.assertAlmostEqual(calculate_rr(self.proposal("short")), 2.0)

    def test_invalid_direction_order_rejected(self):
        p = self.proposal("short")
        p["tp1"] = 105.0
        self.assertFalse(evaluate(p)["ok"])

if __name__ == "__main__":
    unittest.main()
