#!/usr/bin/env python3
"""
紧急退出检测脚本：每分钟运行，检测1分钟内价格异动>3%
若触发，写入 state/emergency_trigger.json
"""
import json
import sys
import subprocess
import time
from pathlib import Path

STATE_DIR = Path("/opt/data/trading_system/state")
TRIGGER_FILE = STATE_DIR / "emergency_trigger.json"
ACTIVE_EXEC = STATE_DIR / "active_execution.json"


def get_1m_candles(inst_id: str, limit: int = 3):
    """通过 OKX CLI 获取 1m K 线"""
    try:
        result = subprocess.run(
            ["okx", "market", "candles", inst_id, "--bar", "1m", "--limit", str(limit)],
            capture_output=True,
            text=True,
            timeout=10
        )
        if result.returncode != 0:
            return None
        return json.loads(result.stdout)
    except Exception:
        return None


def check_emergency():
    # 若无持仓，无需紧急退出
    if not ACTIVE_EXEC.exists():
        return

    active = json.loads(ACTIVE_EXEC.read_text())
    proposal = active.get("proposal", {})
    symbol = proposal.get("symbol", "BTC-USDT-SWAP")

    # 获取最近 2 根 1m K 线
    candles = get_1m_candles(symbol, limit=2)
    if not candles or len(candles) < 2:
        return

    # OKX candles: [ts, o, h, l, c, vol, ...]
    latest = candles[0]
    prev = candles[1]

    latest_open = float(latest[1])
    latest_close = float(latest[4])
    prev_close = float(prev[4])

    change_pct = abs(latest_close - prev_close) / prev_close

    if change_pct > 0.03:
        # 触发紧急退出
        trigger_data = {
            "triggered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "symbol": symbol,
            "prev_close": prev_close,
            "current_price": latest_close,
            "change_pct": change_pct * 100,
            "direction": "up" if latest_close > prev_close else "down",
            "execution_id": active.get("execution_id"),
            "entry_price": proposal.get("entry", {}).get("price_high"),
            "position_direction": proposal.get("direction"),
        }

        TRIGGER_FILE.parent.mkdir(parents=True, exist_ok=True)
        TRIGGER_FILE.write_text(json.dumps(trigger_data, indent=2))

        # 输出到 stdout（会被 no_agent 模式捕获并发送）
        print(f"EMERGENCY TRIGGER: {symbol} {change_pct*100:.2f}% in 1min")
        sys.exit(1)  # 非零退出码触发告警


if __name__ == "__main__":
    check_emergency()
