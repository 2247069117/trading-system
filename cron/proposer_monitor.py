#!/usr/bin/env python3
"""Proposer monitor：按市场状态（regime）决定是否唤醒 Proposer。

设计（2026-09-10，配合网格策略分工）。**2026-09-18 用门自己的 labeler 复测。**

⚠️ 复测有两个版本：第一版在脚本里**重实现**了标签规则，错三处（`SEVERITY` 把 choppy
与 trending 写反；读 `features["trend_slope_pct"]` 而该键在快照里**不存在**，于是
`trending` 永远产不出来；`atr_rank` 用 `atr/atr_p95` 近似而非经验分位），其数字**已作废**。
下面全部来自 `regime.classify`（门自己的函数，脚本不再持有副本）。

- 网格吃震荡（choppy），Proposer 吃趋势（trending/high_volatility）。
- 标签分布（302 小时实测）：choppy **86.1%** / high_volatility 11.6% / trending 2.3%；
  choppy 连续段 7 段，中位 23 小时，最长 120 小时。所以静默意味着 Proposer 绝大部分时间
  不在场 —— 这正是要拿数据审它的原因。
- choppy 期静默。**结论按模板分开看，原注释「A/C 在震荡市历史全熔断」只对 A 成立：**
  * **A：静默有据。** 只算真实离场（排除 48.5h 窗口截断的盯市价）choppy **−0.5801 R**
    （n=342，胜率 19.9%）vs 其他 regime **+0.0011**（n=100），t = −3.48。这是 route B 的
    副作用：旧几何（2.5R 目标）下 A 在 choppy 是 **+0.18**，新几何（3.0R）下转负。
  * **C：静默无据。** choppy **+0.7595 R**（n=36，胜率 52.8%）vs 其他 **+0.3532**（n=29），
    t = 0.84 —— 测不出 choppy 惩罚。C 是**唯一不被 choppy 伤到的模板**，静默把它一起关掉了。
    样本偏小（n=36），只能说「没有证据支持关掉它」，不能说「它一定赚」。
  * **B：每个 regime 都亏，且门禁名单是反的。** 真实离场里 B 几乎只有止损：choppy −0.6147
    （n=296）、trending −1.0869（n=15，胜率 **0%**）、high_volatility −0.8705（n=186，胜率
    **0%**）。门在 **choppy 禁 B**、在 trending/high_volatility **放开 B** —— 恰好把它放在
    表现最差的地方。这条与 `state/regime.json` 的 `disabled_conditions` 有关，改动前需单独确认。
- 「网格吃震荡」这条前提**在 2026-09-17 网格停用后已不成立**。静默现在只由上面的实测
  支撑，不再由「那段时间有网格接管」支撑；重新启用网格时两者的关系要重新确认。
- trending / high_volatility 时唤醒 Proposer 扫描提案。
- regime 缺失/过期（scan cron 挂）→ 保守唤醒，让 Proposer 自己 scan 自愈。
- 有活跃持仓或 halt 时静默（Proposer 跑了也会被 active_execution_or_halt 拒）。

测量工具：`scripts/choppy_silence_evidence.py`（调用 `regime.classify`，1 小时 K 线）。
已知近似：该脚本只能用**当前**资金费率（交易所封装无历史），而 `classify` 也会因
`|funding| ≥ 0.10%` 判 high_volatility；当前值低两个数量级，故视作非约束，但历史极端
资金费期会被本工具低估为 choppy/trending。

**所有静默分支必须输出同一个常量 `proposer:idle`（2026-09-16 修）。**
原实现里「持仓中/halt」分支直接 return（空串），而「choppy」分支 print("regime:" +
label)，两个字符串哈希不同 —— 于是**每次持仓在 choppy 期间平掉，输出就从空串变成
"regime:choppy"，被框架读成「源发生了变化」→ 白唤醒一次 agent**。实测 2026-09-16：
11:45:01 平仓（exchange_flat）→ 11:45:52 唤醒 → 23 次 API / 70k input，产出的提案
当场被 review_gate 拒。静默状态的**表示**不能随静默的**原因**变化 —— 框架只比较
输出字节，它无从知道两个不同的静默串其实是同一个「别跑」的意思。

scan 由独立 cron（supervisor_scan）每 15 分钟执行，保持 regime/snapshot 新鲜，
本 monitor 只读 regime 做闸门，零 token。
"""
import datetime
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store

WAKE_LABELS = ("trending", "high_volatility")
TTL_SECONDS = 3600  # state/regime.json ttl_seconds

# 唯一的静默 token。任何「不该唤醒」的分支都印它，一字不差。
# 用常量而非空串，一是让静默期在 jobs.json 的 monitor_state 里可读，
# 二是杜绝「空串 ↔ 文案」这类表示差异被误读成状态变化。
IDLE = "proposer:idle"


def _regime(store):
    row = store.get("regime", "latest")
    if not row:
        return None, False
    created = row.get("created_at", "")
    fresh = False
    try:
        at = datetime.datetime.fromisoformat(created)
        fresh = (datetime.datetime.now(datetime.timezone.utc) - at).total_seconds() <= TTL_SECONDS
    except (ValueError, TypeError):
        fresh = False
    return row.get("label"), fresh


def main():
    store = Store(ROOT)
    try:
        active = [e for e in store.all("execution") if e.get("state") != "closed"]
        halt = store.get("runtime", "halt")
        if active or halt:
            # 持仓中或有 halt：静默。与下面的 choppy 分支印同一个 token，否则
            # 「平仓」这个动作本身就会被读成变化而唤醒 agent。
            print(IDLE)
            return

        label, fresh = _regime(store)
        if label in WAKE_LABELS and fresh:
            # 趋势市：唤醒 Proposer（每分钟变化 → 每个 tick 都强制扫描评估）
            print("scan_window:" + str(int(time.time() // 60)))
            return
        if not fresh or label is None:
            # regime 缺失/过期：scan cron 挂了或刚重启，保守唤醒让 Proposer 自愈
            print("regime_stale:" + str(int(time.time() // 60)))
            return
        # choppy（或其它非唤醒标签）：静默。
        print(IDLE)
    finally:
        store.close()


if __name__ == "__main__":
    main()