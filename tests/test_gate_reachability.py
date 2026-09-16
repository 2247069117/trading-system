"""闸门可达性：策略制定者能改的旋钮里，必须至少有一个能改变证据模型的结果。

背景（2026-09-16 实测）：`replay.py` 硬编码了出场几何
（`risk = atr * 1.5`、`tp1 = entry + risk * 2.5`、`tp2 = entry + risk * 3.5`），
并且只读 4 个 config 键（close_at_hours / reduce_at_hours /
emergency_move_pct / profit_ratchet）。而 `strategist.TUNABLE` 暴露了 26 个旋钮。

后果：像 `rr_min_medium` 这样的旋钮「可建议但不可验证」——改它对 2053 笔
shadow 结果是逐笔 IDENTICAL 的。任何由这类旋钮构成的候选，其证据必然等于
现任的证据，于是闸门永远不放行，自动晋升循环变成装饰品。

这个测试不修那个问题（修它需要改证据模型本身），它只**钉住现状并给出刻度**：
让「可达旋钮集合」一旦变化就立刻可见。
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import strategist  # noqa: E402

REPLAY = ROOT / "scripts" / "replay.py"

# 证据模型真正会读的 config 键。若 replay.py 增加读取，本集合必须同步扩大——
# 那正是"更多旋钮变得可验证"的信号，是好事，但必须显式确认。
EVIDENCE_READ_KEYS = {"close_at_hours", "reduce_at_hours", "emergency_move_pct",
                      "profit_ratchet"}

# 截至 2026-09-16 实测的硬编码几何。这些必须来自 config 才谈得上"策略可调"。
HARD_CODED_GEOMETRY = ("risk = atr * 1.5", "entry + risk * 2.5", "entry + risk * 3.5")


class GateReachabilityTests(unittest.TestCase):
    def setUp(self):
        self.source = REPLAY.read_text(encoding="utf-8")

    def test_the_evidence_model_reads_only_the_documented_keys(self):
        keys = set(re.findall(r'config\["([a-z_]+)"\]', self.source))
        keys |= set(re.findall(r'config\.get\("([a-z_]+)"', self.source))
        self.assertEqual(
            keys, EVIDENCE_READ_KEYS,
            "replay.py's readable config keys changed. If new keys became readable, that "
            "is GOOD (more tunables become verifiable) - widen EVIDENCE_READ_KEYS and "
            "then extend strategist.TUNABLE so the whitelist stays aligned with evidence.")

    def test_exit_geometry_is_still_hard_coded(self):
        """Pins the defect: the geometry a strategist may tune is not the one simulated.

        When this fails, the geometry became policy-driven - delete this test and
        replace it with one asserting that changing rr_min changes replay output.
        """
        for literal in HARD_CODED_GEOMETRY:
            self.assertIn(literal, self.source,
                          "hard-coded geometry %r disappeared from replay.py - if the "
                          "exit geometry became configurable, rewrite this test to assert "
                          "that a config change moves the simulation." % literal)

    def test_most_tunables_cannot_reach_the_evidence_model(self):
        """The size of the gap, as a number. This is the defect's magnitude."""
        tunable = set(strategist.TUNABLE)
        reachable = tunable & EVIDENCE_READ_KEYS
        unreachable = tunable - EVIDENCE_READ_KEYS
        self.assertGreater(
            len(unreachable), len(reachable),
            "the whitelist shrank toward the evidence model - reconcile this test with "
            "the actual numbers.")
        # 26 tunables, 3 reachable as of 2026-09-16.
        self.assertEqual(len(reachable), 3, "reachable tunable count changed")
        self.assertEqual(len(unreachable), 23, "unreachable tunable count changed")


if __name__ == "__main__":
    unittest.main()
