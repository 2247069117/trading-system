#!/usr/bin/env python3
"""Proposer monitor：按**当前政策下有没有可提案的候选**决定是否唤醒 Proposer。

2026-09-21 改造：唤醒条件从「硬编码 regime 标签」改成「当前政策仍允许的候选」。

## 旧规则为什么错

旧规则是 `label in ("trending", "high_volatility")`。这个名单是 2026-09-10 按当时的
证据写的，理由是「A 在 choppy 是负期望」（复测：choppy −0.5801 R，n=342，t=−3.48，
这条至今成立）。但名单是**把证据烧死在了代码里**：它约束的是「哪些 regime 值得看」，
而真正决定能不能开仓的东西早就不在 regime 标签上，而在政策里。

于是 2026-09-21 baseline-20（AutoPromote 首次自主晋升：A/B 在所有 regime 熔断，只剩 C）
上线后，闸门和政策的判断反了：

* **该醒的时候不醒**：15.53 天历史里，**519 个 choppy tick** 有政策允许的候选
  （C，medium/strong，未被熔断），全部被静默；另有 81 个 neutral tick 同样被静默。
  C 恰好是**唯一不被 choppy 伤到**的模板（choppy +0.7595 R，n=36）。也就是说，
  政策说「choppy 可以做 C」，闸门说「choppy 不许醒」——提案层被自己的闸门饿着。
* **不该醒的时候醒了**：2026-09-21 02:00 regime 从 choppy 翻成 high_volatility，
  02:15:42 闸门把 `proposer:idle` 改成 `scan_window:29832615` 唤醒 agent，
  agent 跑了 2 分 13 秒后发现**一个候选都没有**（全部 weak/none），回 no_signal 并推送。
  纯按标签唤醒 = 用「标签变了」冒充「有机会了」。

根因不是阈值写错，而是**闸门偷偷持有了一份政策的副本**，而政策会被 AutoPromote 自主
晋升改写 —— 副本必然漂移。修法与 `choppy_silence_evidence` 那次同一原则：
闸门只读政策的**入口**（`regime.gate_view`，risk gate 自己用的那个），不自己算证据。

## 新规则

```
有活跃持仓 / halt                         -> 静默（agent 跑了也会被 active_execution_or_halt 拒）
regime 缺失 / 过期 / 无效                  -> 保守唤醒（scan cron 挂 → agent 自愈）
否则：把最近 8 小时的快照按 15 分钟分桶，对每个桶算「当前政策允许且强度够」的候选
  候选集合（近 8 小时并集）为空             -> 静默
  否则                                      -> 唤醒，token 列出这些候选
```

政策口径全部走现成入口，不在本文件重实现：
* 允许哪些模板 = `regime.gate_view(record)["disabled_conditions"]`
  （= risk_gate 判定 `condition_disabled_by_regime` 用的同一个 view）
* 什么强度算数 = `config["allow_weak_signals"]`（risk_gate 的同名条件）
* 信号本身 = `market.signal(snapshot, direction, condition)`（与 scan 输出同一函数）

因此政策以后再变（AutoPromote 熔断/放开某模板），闸门**不写一行代码**就跟着变。

## token 设计（为什么要「8 小时并集」而不是「当前一刻」）

框架只比较 stdout 字节，任何变化都唤醒 agent，所以 token 的形状就是成本：

| token 形状 | 实测唤醒 | 问题 |
|---|---|---|
| 旧规则（标签 + 每分钟戳） | 17.9/天 | 标签变了就醒，没候选也醒 |
| 当前一刻的候选集合 | 19.8/天 | 候选消失也算「变化」→ 白醒 |
| **近 8 小时并集（采用）** | **9.7/天** | 只在「出现新候选」时变 |
| 恒定 token（每段一次） | 4.9/天 | 段中 80% 的新候选被漏掉（不入场） |

并集口径下：候选持续存在 → token 不变 → 不吵；**出现新候选** → token 变 → 醒；
一小时内来回闪烁（live→空→live）也被并集抹平，不会重复唤醒。
代价：候选全部消失后，token 要等它的最后一刻滑出 8 小时窗口才回到 idle，
那一次转变仍会唤醒一次（框架只能比字节，这是它的固有代价，不是本闸门的 bug）。

## 不变式（2026-09-16 那次事故留下的，别改回去）

**所有静默分支必须输出同一个常量 `proposer:idle`（一字不差）。** 原实现里
「持仓中/halt」分支 return 空串、「choppy」分支 print("regime:" + label)，
两个字符串哈希不同 —— 于是**持仓在 choppy 期间平掉时，输出从空串变成
"regime:choppy" 被读成「源发生变化」→ 白唤醒一次 agent**（2026-09-16 实测：
11:45:01 平仓 → 11:45:52 唤醒 → 23 次 API / 70k input，提案当场被 review_gate 拒）。
静默的**表示**不能随静默的**原因**变化。

同类陷阱（2026-09-21 复核确认）：唤醒 token 也**不带时间戳**。旧规则的
`scan_window:<epoch//60>` 每分钟一变，在 trending 里每 15 分钟 tick 都强制唤醒一次，
而 agent 一轮要跑 10~16 分钟 —— 那不是「保持新鲜」，是拿 token 换重复劳动。

scan 由独立 cron（supervisor_scan）每 15 分钟执行，保持 regime/snapshot 新鲜，
本 monitor 只读 store 做闸门，零 token、零 API。
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store, decode, read_json, timestamp  # noqa: E402
from market import signal as market_signal  # noqa: E402
from regime import gate_view  # noqa: E402

TICK_SECONDS = 900          # scan cron 的周期
WINDOW_SECONDS = 8 * 3600   # 并集窗口 = 8 小时
DIRECTIONS = ("long", "short")
CONDITIONS = "ABC"
STRENGTHS = ("weak", "medium", "strong")

# 唯一的静默 token。任何「不该唤醒」的分支都印它，一字不差。
# 用常量而非空串，一是让静默期在 jobs.json 的 monitor_state 里可读，
# 二是杜绝「空串 ↔ 文案」这类表示差异被误读成状态变化。
IDLE = "proposer:idle"


def minute_token(prefix):
    """唤醒 token：带分钟戳，用于「每条 tick 都必须重试」的保守分支。

    只给 regime 缺失/过期和「有快照但一个都读不动」这两种异常用 —— 它们需要
    每 15 分钟重试一次让 agent 自愈，直到数据恢复。正常唤醒分支用并集 token，
    不带时间戳（见文件头）。
    """
    return "%s:%d" % (prefix, int(time.time() // 60))


def _config():
    """读 state/config.json 的原始内容。

    不用 `common.load_config()`：那个走 validate_config，在 mode=live 且环境里
    没有 TRADING_ENABLE_LIVE=YES 时会抛异常。闸门是只读的、不落任何单，不该因为
    一个下单开关而崩掉。两个键都有保守默认值。
    """
    try:
        value = read_json(ROOT / "state" / "config.json")
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _accepted_strengths(config):
    """risk_gate 接受哪些强度：weak 需要 config 里显式打开。"""
    if config.get("allow_weak_signals"):
        return set(STRENGTHS)
    return {"medium", "strong"}


def _tail_snapshots(store, limit):
    """最近的快照，按 15 分钟分桶（最新在前）。

    只读 objects 表的尾部：`Store.all("snapshot")` 会解析整段历史（此刻 5790 行 /
    ~140MB，每天还在长 ~370 行），而闸门只看最近 8 小时。snapshot 的 id 是 uuid4
    且只以 immutable 追加，所以 rowid 顺序就是写入顺序（`Store.all` 本身也依赖
    这个假设）。
    """
    rows = store.db.execute(
        "SELECT payload FROM objects WHERE kind='snapshot' ORDER BY rowid DESC LIMIT ?",
        (int(limit),)).fetchall()
    buckets = {}
    for (payload,) in rows:
        value = decode(payload)
        buckets.setdefault(int(timestamp(value["created_at"]) // TICK_SECONDS * TICK_SECONDS),
                           []).append(value)
    return buckets


def _live_set(snapshots, banned, accepted):
    """这一个桶里「政策允许且强度够」的候选，外加成功求值的信号个数。

    第二个返回值用来区分「没有候选」和「数据读不动」——前者静默、后者保守唤醒。
    所以「能求值」只取决于快照本身，**与熔断名单无关**：政策把 A/B/C 全禁掉时
    应当是「没有可提案的东西」（静默），而不是「数据坏了」（唤醒）。
    """
    found, evaluated = set(), 0
    for snapshot in snapshots:
        for direction in DIRECTIONS:
            for condition in CONDITIONS:
                try:
                    result = market_signal(snapshot, direction, condition)
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    continue
                evaluated += 1
                if condition not in banned and result.get("strength") in accepted:
                    found.add("%s|%s|%s" % (snapshot["symbol"], direction, condition))
    return found, evaluated


def main():
    store = Store(ROOT)
    try:
        active = [e for e in store.all("execution") if e.get("state") != "closed"]
        if active or store.get("runtime", "halt"):
            # 持仓中或有 halt：静默。与下面的静默分支印同一个 token，否则
            # 「平仓」这个动作本身就会被读成变化而唤醒 agent。
            print(IDLE)
            return

        # regime 的读取口径 = risk gate 自己的 gate_view（含 TTL 与 neutral 回退），
        # 不在本文件重实现。
        view = gate_view(store.get("regime", "latest"))
        if view.get("state") not in ("assessed", "disabled"):
            # regime 缺失/过期/无效：scan cron 挂了或刚重启，保守唤醒让 Proposer 自愈。
            print(minute_token("regime_stale"))
            return

        config = _config()
        banned = set(view.get("disabled_conditions") or [])
        accepted = _accepted_strengths(config)
        top_n = int(config.get("scan_top_n") or 4)
        buckets = _tail_snapshots(store, max(int(WINDOW_SECONDS / TICK_SECONDS) * top_n * 2, 64))
        if not buckets:
            print(IDLE)
            return

        # 窗口按**时间**取，不按「最近 N 个桶」：scan cron 断一段再恢复时，
        # 断点前的桶会落在 8 小时之外而自然滑出，不会伪装成「刚出现过」。
        newest = max(buckets)
        union, evaluated = set(), 0
        for tick in sorted(buckets, reverse=True):
            if tick > newest or newest - tick > WINDOW_SECONDS:
                continue
            found, count = _live_set(buckets[tick], banned, accepted)
            union |= found
            evaluated += count

        if not union and not evaluated:
            # 有快照、但一条信号都算不出来：数据格式坏了，保守唤醒让它自愈，
            # 不要静默成「没有机会」。
            print(minute_token("regime_stale"))
            return
        if not union:
            print(IDLE)
            return
        print("scan_window:" + ",".join(sorted(union)))
    finally:
        store.close()


if __name__ == "__main__":
    main()
