"""闸门可达性：策略制定者能改的旋钮，必须真能改变证据模型的结果。

背景（2026-09-16 实测并修复）：`replay.py` 曾硬编码出场几何
（`risk = atr * 1.5`、`tp1 = entry + risk * 2.5`、`tp2 = entry + risk * 3.5`），
且只读 4 个 config 键。后果：`rr_min_medium` 2.5→1.5 对 2053 笔 shadow 结果
**逐笔完全相同** → 任何候选的证据都等于现任的证据 → 闸门永不放行，
自动晋升循环是装饰品。

修法：几何进政策（`stop_atr_mult` / `tp1_r_mult` / `tp2_r_mult`），
且回放套用 live 的准入标准（`rr_min_*`、摩擦地板）。

本测试断言**修复后的性质**，而不是钉住缺陷：
1. 证据模型的可读 config 键集合 == 已知集合（变化必须显式确认）
2. 每个「声明为可调」的旋钮，要么能进证据模型，要么被明确记录为不可达
3. 几何是政策而非字面量，且默认值保持历史数值（证据可复现）
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import strategist  # noqa: E402
from replay import DEFAULT_GEOMETRY, geometry  # noqa: E402

REPLAY = ROOT / "scripts" / "replay.py"

# 证据模型会读的 config 键，以字面量形式出现在 replay.py 里。
# 扩大它 = 更多旋钮变得可验证，是好事，但必须显式确认。
EVIDENCE_READ_KEYS = {"close_at_hours", "reduce_at_hours", "emergency_move_pct",
                      "profit_ratchet", "taker_fee_pct", "expected_slippage_pct",
                      "expected_funding_pct", "max_friction_r"}
# 几何键由 `geometry()` 用变量键读取，所以正则看不见它们——单独声明并单独断言
# （见 test_geometry_is_policy_not_literals）。
GEOMETRY_KEYS = {"stop_atr_mult", "tp1_r_mult", "tp2_r_mult"}
# 经 `risk_gate.rr_threshold` 进入证据模型（replay 里没有它们的字面量）。
VIA_RR_THRESHOLD = {"rr_min_strong", "rr_min_medium", "rr_min_weak"}
# 经 `regime.policy` 进入证据模型：回放按候选自己的禁用名单剔除候选（`_gate_at`），
# 所以这个键真的会改变证据。它不是以 `config["..."]` 字面量出现，而是在
# `regime_policy(config)` 里被读到。
VIA_REGIME_POLICY = {"disabled_conditions"}

REACHABLE = EVIDENCE_READ_KEYS | GEOMETRY_KEYS | VIA_RR_THRESHOLD | VIA_REGIME_POLICY

# 声明为可调、但证据模型【结构性无法】判断的旋钮，附一句理由。它们不改变单笔的
# R 倍数结果：运维节奏（poll/ttl/scan/cooldown）、执行层守卫（IOC 限价带、价差门、
# 入场偏差门）、风险预算（risk_cap 改变仓位大小，而证据以每单位风险的 R 计）、
# 以及闸门参数本身。
OPERATIONAL_TUNABLES = {
    "scan_top_n": "选币广度，不改变单笔模拟",
    "min_quote_volume_24h": "流动性门槛，不改变单笔模拟",
    "max_spread_pct": "入场价差门（执行层）",
    "max_entry_deviation_pct": "入场偏差门（执行层）",
    "proposal_ttl_seconds": "提案时效（运维）",
    "snapshot_ttl_seconds": "快照时效（运维）",
    "poll_seconds": "轮询节奏（运维）",
    "cooldown_seconds": "开仓冷却（运维）",
    "slippage_pct": "IOC 限价带，是守卫不是成本；成本由 expected_* 计价",
    "risk_cap_strong": "改变仓位大小；证据以 R 计，与仓位无关",
    "risk_cap_medium": "改变仓位大小；证据以 R 计，与仓位无关",
    "risk_cap_weak": "改变仓位大小；证据以 R 计，与仓位无关",
    "challenger_min_samples": "闸门参数本身，不是策略",
    "challenger_min_profit_factor": "闸门参数本身，不是策略",
    "challenger_max_drawdown_ratio": "闸门参数本身，不是策略",
    "canary_max_open_positions": "灰度并发上限（运维）",
    "allow_weak_signals": "信号准入；weak 档在 _candidate 里被直接排除",
}
# 通过 `_passes_entry_standard` 进入证据模型的旋钮（不是以 config["..."] 字面量出现）
VIA_ENTRY_STANDARD = {"max_friction_r", "rr_min_strong", "rr_min_medium", "rr_min_weak"}

class GateReachabilityTests(unittest.TestCase):
    def setUp(self):
        self.source = REPLAY.read_text(encoding="utf-8")

    def test_the_evidence_model_reads_only_the_documented_keys(self):
        keys = set(re.findall(r'config\["([a-z_]+)"\]', self.source))
        keys |= set(re.findall(r'config\.get\("([a-z_]+)"', self.source))
        keys |= set(re.findall(r'\(config or \{\}\)\.get\("([a-z_]+)"', self.source))
        self.assertEqual(
            keys, EVIDENCE_READ_KEYS,
            "replay.py's readable config keys changed. New keys are GOOD (more tunables "
            "become verifiable): widen EVIDENCE_READ_KEYS, then make sure the key is "
            "in strategist.TUNABLE so a candidate can actually propose it.")

    def test_geometry_is_policy_not_literals(self):
        """The rig must simulate the geometry the policy names, not its own constants."""
        for literal in ("risk = atr * 1.5", "entry + risk * 2.5", "entry + risk * 3.5"):
            self.assertNotIn(literal, self.source,
                             "hard-coded geometry %r is back in replay.py" % literal)
        self.assertIn("DEFAULT_GEOMETRY", self.source)
        # defaults preserve the historical numbers, so old evidence stays reproducible
        self.assertEqual(DEFAULT_GEOMETRY, {"stop_atr_mult": 1.5, "tp1_r_mult": 2.5,
                                            "tp2_r_mult": 3.5})
        # ...but policy overrides them, per key, leaving the rest at the default
        overridden = geometry({"stop_atr_mult": 2.0})
        self.assertEqual(overridden["stop_atr_mult"], 2.0)
        self.assertEqual(overridden["tp1_r_mult"], 2.5)

    def test_every_tunable_is_either_reachable_or_explicitly_operational(self):
        """The defect was a silent middle: 23 knobs that looked adjustable and were not.

        A tunable may only be unreachable to the evidence model if it is listed in
        OPERATIONAL_TUNABLES with a reason. The check is exhaustiveness-based: adding a
        knob to the whitelist forces a decision about which side it belongs on.
        """
        tunable = set(strategist.TUNABLE)
        reachable = tunable & REACHABLE
        unexplained = (tunable - reachable - set(OPERATIONAL_TUNABLES))
        self.assertEqual(
            unexplained, set(),
            "these tunables are neither readable by the evidence model nor declared "
            "operational: %s. Either make the rig read them, or justify them in "
            "OPERATIONAL_TUNABLES." % sorted(unexplained))
        # And the reverse: nothing may sit in OPERATIONAL_TUNABLES that is actually reachable.
        self.assertEqual(set(OPERATIONAL_TUNABLES) & REACHABLE, set(),
                         "these are reachable now - remove them from OPERATIONAL_TUNABLES")
        # Nothing in the maps may be a knob that no longer exists.
        self.assertEqual(set(OPERATIONAL_TUNABLES) - tunable, set())
        # The geometry must be proposeable, and rr_min must be acknowledged as reachable.
        self.assertEqual(GEOMETRY_KEYS & tunable, GEOMETRY_KEYS)
        self.assertEqual(VIA_RR_THRESHOLD & tunable, VIA_RR_THRESHOLD)

    def test_geometry_reaches_the_whitelist_so_a_candidate_can_propose_it(self):
        for key in DEFAULT_GEOMETRY:
            self.assertIn(key, strategist.TUNABLE,
                          "%s can be simulated but not proposed - the original defect "
                          "in reverse" % key)

    def test_the_entry_standard_really_filters_candidates(self):
        """`_passes_entry_standard` must use the SAME threshold the live gate uses.

        If the rig kept its own copy, a candidate lowering `rr_min_medium` would again be
        simulated under the old standard and its evidence would again be identical.
        """
        from market import signal
        from replay import _candidate
        from risk_gate import rr_threshold
        self.assertEqual(rr_threshold({"rr_min_medium": 1.5}, "medium"), 1.5)
        self.assertEqual(rr_threshold({}, "medium"), 2.5)     # historical default
        self.assertIn("rr_threshold", self.source)

        snapshot = {"symbol": "BTC-USDT-SWAP", "price": 100.0,
                    "created_at": "2026-09-16T00:00:00+00:00",
                    "snapshot_id": "s" * 32, "funding": 0.0,
                    "features": {"atr": 1.5, "rsi_1h": 25.0, "rsi_4h": 60.0,
                                 "high_24h": 110.0, "low_24h": 90.0,
                                 "high_7d": 105.0, "low_7d": 95.0,
                                 "closed_4h": 106.0, "closed_1h": 100.0,
                                 "macd_dif": -1.0, "macd_dea": -1.0,
                                 "volume_4h_ratio": 2.0, "lower_wick_ratio": 2.0,
                                 "upper_wick_ratio": 2.0},
                    "candles_1h": [], "candles_4h": []}
        # Guard the fixture itself: the original defect hid behind a fixture that did not
        # actually produce the signal it claimed to test.
        strength = signal(snapshot, "long", "B")["strength"]
        self.assertEqual(strength, "strong",
                         "fixture must produce a strong long-B signal, got %r - the "
                         "assertions below would be vacuous" % strength)

        default = _candidate(snapshot, "long", "B", "baseline", "v", "market-2", "h" * 64,
                             dict(_BASE_CONFIG))
        self.assertIsNotNone(default, "default geometry must clear the default standard")

        # The SAME snapshot and the SAME geometry, only the standard moved: the trade the
        # default standard accepts must be refused once the bar rises above its R:R.
        rr = ((default["tp1"] - default["entry"]) / (default["entry"] - default["stop"]))
        raised = _candidate(snapshot, "long", "B", "baseline", "v", "market-2", "h" * 64,
                            dict(_BASE_CONFIG, rr_min_strong=rr + 1.0))
        self.assertIsNone(raised,
                          "the rig is still blind to rr_min: raising it above the trade's "
                          "own %.3fR did not remove the candidate" % rr)

        # And the geometric knobs: a geometry that fails the entry standard is dropped too.
        tiny = _candidate(snapshot, "long", "B", "baseline", "v", "market-2", "h" * 64,
                          dict(_BASE_CONFIG, stop_atr_mult=0.1))
        self.assertIsNone(tiny, "a sub-ATR stop must not survive the friction floor")


_BASE_CONFIG = {"taker_fee_pct": .0005, "expected_slippage_pct": .0005,
                "expected_funding_pct": .0003, "max_friction_r": 0.10,
                "rr_min_strong": 2.0, "rr_min_medium": 2.5, "rr_min_weak": 3.0}


if __name__ == "__main__":
    unittest.main()
