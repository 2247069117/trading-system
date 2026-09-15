#!/usr/bin/env python3
"""Proposer monitor：按市场状态（regime）决定是否唤醒 Proposer。

设计（2026-09-10，配合网格策略分工）：
- 网格吃震荡（choppy），Proposer 吃趋势（trending/high_volatility）。
- choppy 时 Proposer 静默：B 模板已被 regime 门卫禁用，A/C 在震荡市历史全熔断，
  唤醒只会烧 token + 推 no_signal。grid 由 GridMonitor cron 独立管理。
- trending / high_volatility 时唤醒 Proposer 扫描提案（B 模板解禁）。
- regime 缺失/过期（scan cron 挂）→ 保守唤醒，让 Proposer 自己 scan 自愈。
- 有活跃持仓或 halt 时静默（Proposer 跑了也会被 active_execution_or_halt 拒）。

scan 由独立 cron（supervisor_scan）每 15 分钟执行，保持 regime/snapshot 新鲜，
本 monitor 只读 regime 做闸门，零 token。
"""
import datetime
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store

WAKE_LABELS = ("trending", "high_volatility")
TTL_SECONDS = 3600  # state/regime.json ttl_seconds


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
            return  # 空输出 → monitor 输出不变 → 不唤醒 agent

        label, fresh = _regime(store)
        if label in WAKE_LABELS and fresh:
            # 趋势市：唤醒 Proposer（每分钟变化 → 强制扫描评估）
            import time
            print("scan_window:" + str(int(time.time() // 60)))
            return
        if not fresh or label is None:
            # regime 缺失/过期：scan cron 挂了或刚重启，保守唤醒让 Proposer 自愈
            import time
            print("regime_stale:" + str(int(time.time() // 60)))
            return
        # choppy（或其它非唤醒标签）：静默。固定字符串 + 无时间戳，
        # monitor 哈希不变 → 不唤醒 agent → 零 token 零推送。
        print("regime:" + label)
    finally:
        store.close()


if __name__ == "__main__":
    main()