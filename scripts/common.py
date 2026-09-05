"""
共享工具：OKX API 调用、状态读写、JSON schema 校验
"""
import json
import os
import time
from pathlib import Path
from typing import Optional, Dict, Any, List

ROOT = Path("/opt/data/trading_system")
PROPOSALS_DIR = ROOT / "proposals"
VERDICTS_DIR = ROOT / "verdicts"
EXECUTIONS_DIR = ROOT / "executions"
ARCHIVE_DIR = ROOT / "archive"
STATE_DIR = ROOT / "state"

CONFIG_PATH = STATE_DIR / "config.json"
ACTIVE_EXEC_PATH = STATE_DIR / "active_execution.json"


def load_config() -> Dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text())


def save_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    return json.loads(path.read_text())


def get_active_execution() -> Optional[Dict[str, Any]]:
    return load_json(ACTIVE_EXEC_PATH)


def set_active_execution(data: Optional[Dict[str, Any]]) -> None:
    if data is None:
        if ACTIVE_EXEC_PATH.exists():
            ACTIVE_EXEC_PATH.unlink()
    else:
        save_json(ACTIVE_EXEC_PATH, data)


def archive_proposal(proposal_id: str, outcome: str, metadata: Dict[str, Any]) -> None:
    """归档提案到 archive/，outcome: 'executed' / 'rejected' / 'expired'"""
    proposal_path = PROPOSALS_DIR / f"{proposal_id}_proposal.json"
    verdict_path = VERDICTS_DIR / f"{proposal_id}_verdict.json"

    archive_data = {
        "proposal_id": proposal_id,
        "outcome": outcome,
        "archived_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "metadata": metadata,
        "proposal": load_json(proposal_path),
        "verdict": load_json(verdict_path),
    }

    archive_path = ARCHIVE_DIR / f"{proposal_id}_{outcome}.json"
    save_json(archive_path, archive_data)

    # 清理 proposals/verdicts 原始文件
    if proposal_path.exists():
        proposal_path.unlink()
    if verdict_path.exists():
        verdict_path.unlink()


def list_recent_rejections(limit: int = 20) -> List[Dict[str, Any]]:
    """读取最近 N 条被拒绝的提案归档"""
    archives = sorted(ARCHIVE_DIR.glob("*_rejected.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [load_json(p) for p in archives[:limit]]


def count_rejection_tags(tag: str, lookback: int = 20) -> int:
    """统计某个拒绝标签在最近 N 条归档中出现的次数"""
    recent = list_recent_rejections(limit=lookback)
    count = 0
    for item in recent:
        verdict = item.get("verdict") or {}
        tags = verdict.get("rejection_tags", [])
        if tag in tags:
            count += 1
    return count


def gen_proposal_id() -> str:
    """生成提案 ID：YYYYMMDD_HHMM"""
    return time.strftime("%Y%m%d_%H%M", time.gmtime())


# OKX MCP 工具调用封装（通过 hermes_tools 或 MCP）
def okx_market_ticker(inst_id: str) -> Dict[str, Any]:
    """获取 tiker 数据"""
    # 实际调用通过 MCP 工具，此处仅为占位
    # 在 agent 中直接调用 mcp__okx_trade_mcp__market_get_ticker
    raise NotImplementedError("在 agent 中通过 MCP 调用")


def okx_candles(inst_id: str, bar: str = "1H", limit: int = 48) -> List[Dict]:
    raise NotImplementedError("在 agent 中通过 MCP 调用")


def okx_atr(inst_id: str, period: int = 14, bar: str = "1H", limit: int = 100) -> float:
    """计算 ATR"""
    candles = okx_candles(inst_id, bar, limit)
    if len(candles) < period + 1:
        raise ValueError(f"K线数量不足: {len(candles)} < {period+1}")

    # OKX candles 格式：[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
    trs = []
    for i in range(1, len(candles)):
        high = float(candles[i][2])
        low = float(candles[i][3])
        prev_close = float(candles[i-1][4])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    # 简单平均（可以用 EMA 更精确）
    atr = sum(trs[-period:]) / period
    return atr


def calculate_atr_percentile(inst_id: str, period: int, bar: str, lookback_days: int, percentile: int) -> tuple[float, float]:
    """
    返回 (当前 ATR, 历史分位数阈值)
    """
    # 估算需要的 K 线数量：1H bar * 24 * lookback_days
    limit = 24 * lookback_days + period + 10
    candles = okx_candles(inst_id, bar, limit)

    if len(candles) < period + 1:
        raise ValueError(f"K线数量不足: {len(candles)}")

    # 计算每根 K 线的 ATR
    atrs = []
    for i in range(period, len(candles)):
        trs = []
        for j in range(i - period + 1, i + 1):
            high = float(candles[j][2])
            low = float(candles[j][3])
            prev_close = float(candles[j-1][4])
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            trs.append(tr)
        atr = sum(trs) / period
        atrs.append(atr)

    current_atr = atrs[-1]
    sorted_atrs = sorted(atrs[:-1])  # 排除当前
    idx = int(len(sorted_atrs) * percentile / 100)
    threshold = sorted_atrs[idx] if idx < len(sorted_atrs) else sorted_atrs[-1]

    return current_atr, threshold
