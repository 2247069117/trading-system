#!/usr/bin/env python3
"""verifier_monitor self-test — 只有「有待审提案」才唤醒。

## 守的是什么

**token 的形状就是成本。** 框架逐字节比较 monitor 的 stdout 与上次唤醒时的哈希
（`cron/monitor.py:check_monitor`），任何字节差异都会唤醒 agent，逐字节相同则抑制。
旧写法 `print("\\n".join(pending_ids))` 有一个很贵的边角：最后一个 pending 提案
离开列表时（被审完 / 被拒 / 被 review_timeout 回收），输出从 `"<id>"` 翻成 `""`，
被读成「源变了」→ 白唤醒一次 agent：

    2026-09-23 00:50:15 唤醒（真：提案 5fadb552 待审）
    2026-09-23 00:54:15 提案被 review_timeout 终局回收（第 12 例）
    2026-09-23 01:05:15 唤醒（假：列表空了）→ 936s / 28 次 API / ~110 万 input token
                        还占着 already-running 锁吞掉 3 个 tick，收尾只能报「无待审提案」

所以「空」必须是**粘滞**的：列表清空时回落到上一次的非空 token，而不是 `""`。

## 用例钉住的语义

- 用例 1：无待审 + 无状态文件 → 输出空（首轮基线，不唤醒）
- 用例 2：有提案 → 输出该 id（真唤醒）
- 用例 3：**同一个 id 从 pending 变成非 pending 后，输出必须逐字节不变** ← 本次回归
- 用例 4：新提案出现 → 输出变（真唤醒）
- 用例 5：**非空集合缩小仍要变**（还有活没干完），只有「变成空」不值得唤醒
- 用例 6：同一状态跑两次 → 逐字节相同（monitor 必须确定性，否则每 tick 都唤醒）
- 用例 7：状态文件损坏 → 回落空值且不崩（monitor 崩溃 = 静默停摆）
- 用例 8：状态文件落在 $HERMES_HOME/state/ 且只记「上次播报过的非空 token」

状态文件一律指向临时 HERMES_HOME，绝不碰生产的 /opt/data/state/。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
MONITOR = HERE / "verifier_monitor.py"
PYTHON = sys.executable or "/usr/bin/python3"

FAILURES = []


def check(name, got, want):
    if got == want:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name}\n         got  {got!r}\n         want {want!r}")
        FAILURES.append(name)


def run(root, hermes_home):
    """跑一次 monitor，返回 (框架会哈希的 stdout, 原始 stdout, 退出码)。"""
    env = dict(os.environ)
    env.update({
        "TRADING_SYSTEM_ROOT": str(root),
        "HERMES_HOME": str(hermes_home),
        "TRADING_ENABLE_LIVE": "YES",
    })
    proc = subprocess.run([PYTHON, str(MONITOR)], capture_output=True, text=True, env=env, timeout=120)
    return proc.stdout.strip(), proc.stdout, proc.returncode


def make_store(root, proposals):
    """proposals: {id: state} —— 用系统自己的 Store 写，不用字面量拼库。

    每次都先清空全部 proposal 行：这是**构造**一个世界，不是**增量**修改它。
    否则上一个用例的提案会留在库里，用例之间的输出互相污染（首版就踩了：
    用例 4 的 'b' 没被清掉，用例 5 读成三元素集合）。
    """
    sys.path.insert(0, str(HERE))
    from common import Store
    store = Store(root)
    try:
        with store.db:
            store.db.execute("DELETE FROM objects WHERE kind='proposal'")
        for pid, state in proposals.items():
            store.put("proposal", pid, {"proposal": {"proposal_id": pid}, "state": state})
    finally:
        store.close()


def case_root():
    return Path(tempfile.mkdtemp(prefix="vmon_root_"))


def main():
    roots = []
    try:
        # 1. 无待审 + 无状态文件 → 空（首轮基线）
        root, home = case_root(), Path(tempfile.mkdtemp(prefix="vmon_home_"))
        roots += [root, home]
        make_store(root, {})
        out, raw, rc = run(root, home)
        check("1 无待审无状态文件 → 空", (out, rc), ("", 0))

        # 2. 有提案 → 输出该 id
        make_store(root, {"a" * 32: "pending"})
        out_pending, _, rc = run(root, home)
        check("2 待审提案 → 输出该 id", (out_pending, rc), ("a" * 32, 0))

        # 3. 回归：同一 id 从 pending 变非 pending → 输出必须逐字节不变
        make_store(root, {"a" * 32: "reviewing"})
        out_cleared, raw_cleared, rc = run(root, home)
        check("3 提案被审掉后 → 输出不变（粘滞，不唤醒）", (out_cleared, rc), (out_pending, 0))
        check("3b 原始 stdout 也逐字节相同", raw_cleared, "a" * 32 + "\n")

        # 4. 新提案出现 → 输出变（真唤醒）
        make_store(root, {"b" * 32: "pending"})
        out_new, _, rc = run(root, home)
        check("4 新提案 → 输出变化（唤醒）", (out_new, rc), ("b" * 32, 0))

        # 5. 非空集合缩小 → 仍要变（还有活没干完）
        make_store(root, {"c" * 32: "pending", "d" * 32: "pending"})
        out_two, _, _ = run(root, home)
        check("5 两个待审 → 排序后逐行", out_two, "\n".join(sorted(["c" * 32, "d" * 32])))
        make_store(root, {"d" * 32: "pending"})
        out_one_left, _, _ = run(root, home)
        check("5b 缩小但非空 → 输出变化（唤醒）", out_one_left, "d" * 32)
        check("5c 缩小确实与两元素时不同", out_one_left != out_two, True)

        # 6. 确定性：同一状态两次跑 → 逐字节相同
        again, _, _ = run(root, home)
        check("6 同状态两次 → 逐字节相同", again, out_one_left)

        # 7. 状态文件损坏 → 回落空值且不崩
        home_bad = Path(tempfile.mkdtemp(prefix="vmon_home_"))
        roots.append(home_bad)
        (home_bad / "state").mkdir(parents=True, exist_ok=True)
        (home_bad / "state" / "verifier_monitor_state.json").write_text("{not json", encoding="utf-8")
        root_idle = case_root()
        roots.append(root_idle)
        make_store(root_idle, {})
        out_bad, _, rc = run(root_idle, home_bad)
        check("7 状态文件损坏 → 空值且不崩", (out_bad, rc), ("", 0))

        # 8. 状态文件位置与内容
        state_file = home / "state" / "verifier_monitor_state.json"
        check("8a 状态文件落在 $HERMES_HOME/state/", state_file.exists(), True)
        check("8b 记录上次播报的非空 token", json.loads(state_file.read_text())["last_token"], "d" * 32)
    finally:
        for path in roots:
            shutil.rmtree(path, ignore_errors=True)

    if FAILURES:
        print(f"\n{len(FAILURES)} 个用例失败：{', '.join(FAILURES)}")
        return 1
    print("\n全部用例通过：只有「有待审提案」才唤醒，列表清空不再白唤醒。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
