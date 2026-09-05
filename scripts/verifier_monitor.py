#!/usr/bin/env python3
"""
Verifier monitor：扫描 proposals/ 目录，发现未审核提案时输出提案ID
输出稳定（无时间戳），便于 monitor 模式检测变化
"""
import sys
from pathlib import Path

PROPOSALS_DIR = Path("/opt/data/trading_system/proposals")
VERDICTS_DIR = Path("/opt/data/trading_system/verdicts")


def find_pending_proposals():
    """返回未审核的提案 ID 列表（已排序）"""
    if not PROPOSALS_DIR.exists():
        return []

    pending = []
    for proposal_file in sorted(PROPOSALS_DIR.glob("*_proposal.json")):
        proposal_id = proposal_file.stem.replace("_proposal", "")
        verdict_file = VERDICTS_DIR / f"{proposal_id}_verdict.json"
        if not verdict_file.exists():
            pending.append(proposal_id)

    return pending


if __name__ == "__main__":
    pending = find_pending_proposals()
    if pending:
        # 输出提案 ID 列表（每行一个，稳定无时间戳）
        for pid in pending:
            print(pid)
    # 无待审提案时输出空，monitor 会跳过 agent 调用
