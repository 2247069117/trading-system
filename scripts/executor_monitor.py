#!/usr/bin/env python3
"""
Executor monitor：检查 state/active_execution.json 是否存在
存在则输出 execution_id（稳定无时间戳），不存在则输出空
"""
import json
import sys
from pathlib import Path

ACTIVE_EXEC = Path("/opt/data/trading_system/state/active_execution.json")


def check_active_execution():
    """返回 execution_id 或 None"""
    if not ACTIVE_EXEC.exists():
        return None

    try:
        data = json.loads(ACTIVE_EXEC.read_text())
        # 输出 execution_id + execution_state（稳定字段，不含时间戳）
        exec_id = data.get("execution_id", "unknown")
        state = data.get("execution_state", "unknown")
        return f"{exec_id}:{state}"
    except Exception as e:
        # 文件损坏也唤醒 agent，让它处理
        return "corrupted"


if __name__ == "__main__":
    result = check_active_execution()
    if result:
        print(result)
    # 无持仓时输出空，monitor 会跳过 agent 调用
