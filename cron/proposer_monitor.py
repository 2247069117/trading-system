#!/usr/bin/env python3
"""Proposer monitor：按市场状态（regime）决定是否唤醒 Proposer。

设计（2026-09-10，配合网格策略分工）：
- 网格吃震荡（choppy），Proposer 吃趋势（trending/high_volatility）。
- choppy 时 Proposer 静默：B 模板已被 regime 门卫禁用，A/C 在震荡市历史全熔断，
  唤醒只会烧 token + 推 no_signal。grid 由 GridMonitor cron 独立管理。
- trending / high_volatility 时唤醒 Proposer 扫描提案（B 模板解禁）。
- regime 缺失/过期（scan cron 挂）→ 保守唤醒，让 Proposer 自己 scan 自愈。
- 有活跃持仓或 halt 时静默（Proposer 跑了也会被 active_execution_or_halt 拒）。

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