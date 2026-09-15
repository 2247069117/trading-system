#!/usr/bin/env python3
"""Lesson Writer monitor：按「是否有新结算交易」决定是否唤醒心法作者。

设计（issue #28）：
- 心法作者只在有新结算交易、且距上次复盘超过冷却期时被唤醒；其余时间零 token。
- 用 lessons.peek（只读）做闸门，不用 lessons.wake —— wake 会记录运行并写
  lessons_run，monitor 一旦调用就把 agent 该有的唤醒吃掉了。
- 不可唤醒时输出**固定字符串**（哈希不变 → cron 不唤醒 agent），绝不把
  「距上次复盘 N 分钟」这类随时间变化的文字放进输出：那会让每一轮的输出都不同，
  agent 会在整个冷却期里每 30 分钟被叫醒一次却无事可做（空跑烧 token）。
  需要看人类可读原因时用 `lessons.py peek`，不要让它进 monitor 输出。
- 可唤醒时输出带分钟粒度时间戳的字符串：每轮不同 → 强制唤醒 agent 走一遍流程；
  agent 调用 wake 后 last_count 更新，peek 随即转 false，输出回到固定串 → 恢复静默。

零 token、无网络调用，只读本地 SQLite。
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store
from lessons import peek

IDLE = "lessons:idle"


def main():
    store = Store(ROOT)
    try:
        gate = peek(store)
        if gate.get("wake"):
            print("lessons_wake:%s:settled=%s" % (int(time.time() // 60), gate.get("settled_trades")))
        else:
            print(IDLE)
    finally:
        store.close()


if __name__ == "__main__":
    main()
