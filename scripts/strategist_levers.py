#!/usr/bin/env python3
"""Does the Strategist's OWN action space move expectancy? And can it see the B problem?

Two questions, because "what is the strategy maker for" depends on both:

  1. Can it DIAGNOSE? Its context carries `analytics`, whose groups are keyed by
     (symbol, direction, strategy_hash) - not by template. If per-template performance is
     absent, a model reading that context cannot discover that template B is the loss
     source, no matter how capable it is.
  2. Can it ACT? Its 29 tunables are numeric parameters. `rr_min_*` is the one that selects
     which candidates trade at all, so this sweeps it alone (geometry fixed) to see whether
     the space contains a lever at all.

Read-only.
"""
import collections
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, load_config, net_rr, round_trip_cost_fraction   # noqa: E402
from market import signal                                                 # noqa: E402
from replay import _candidate, _simulate                                  # noqa: E402
from strategy_registry import strategy_identity, strategy_key             # noqa: E402

config = load_config()
store = Store(ROOT)
version = config["strategy_version"]
strategy = store.get("strategy", strategy_key(config["strategy_id"], version))
strategy_hash = strategy_identity(strategy)

print("=== 一、Strategist 能看到什么（analytics 的分组键）===")
from analytics import summarize
report = summarize(store)
groups = report.get("groups") or []
shadow = report.get("shadow_groups") or []
print("  groups（实盘）键: %s" % sorted(groups[0].keys()) if groups else "  无")
print("  shadow_groups 键: %s" % sorted(shadow[0].keys()) if shadow else "  无")
has_condition = any("condition" in row for row in (groups + shadow))
print("  **分组里含 condition（模板）吗: %s**" % ("是" if has_condition else "否 —— 看不到按模板的成绩"))
print()
recent = store.all("trade_result")[-20:]
print("  recent_trades 字段: %s" % sorted(recent[0].keys()) if recent else "  无")
print("  recent_trades 含 condition 吗: %s"
      % ("是" if recent and "condition" in recent[0] else "否"))
print()
print("  candidate schema 能表达的字段: changes(TUNABLE) / symbols_add / symbols_remove /")
print("                               allow_weak_signals / grid")
print("  → 能否提议「禁用模板 B」: **能**（`disabled_conditions` 现在是 policy 键；")
print("     回放按候选自己的名单剔除候选，所以该提案有自己的证据，不再与现任逐字节相同）")
print("  → 能否提议新模板:        **不能**（模板是 market.signal 的硬编码）")

print()
print("=== 二、它唯一的「选择」杠杆 rr_min_* 能否移动期望 ===")
floor = round_trip_cost_fraction(config) / config["max_friction_r"]
print("  net_rr(tp1_r_mult=%.1f) = %.4f  → rr_min 上限 %.4f"
      % (config["tp1_r_mult"], net_rr(config["tp1_r_mult"], floor, config),
         net_rr(config["tp1_r_mult"], floor, config)))

by_symbol = collections.defaultdict(list)
for item in store.all("snapshot"):
    by_symbol[item["symbol"]].append(item)


def sweep(label, **over):
    conf = {**config, **over}
    ceiling = net_rr(conf["tp1_r_mult"], floor, conf)
    for grade in ("strong", "medium"):
        value = conf.get("rr_min_" + grade)
        if value is not None and value >= ceiling:
            print("  %-34s 自锁(rr_min_%s=%.2f ≥ %.4f)" % (label, grade, value, ceiling))
            return
    horizon = 194
    rows = []
    for symbol, items in by_symbol.items():
        items.sort(key=lambda r: r["created_at"])
        for index, current in enumerate(items):
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    if signal(current, direction, condition)["strength"] in ("none", "weak"):
                        continue
                    cand = _candidate(current, direction, condition, conf["strategy_id"],
                                      version, conf["feature_version"], strategy_hash, conf)
                    if not cand:
                        continue
                    rows.append(_simulate(cand, future, conf)["net_pnl"])
    if not rows:
        print("  %-34s 0 条候选" % label)
        return
    print("  %-34s n=%-6d mean %+8.4f R  胜率 %4.1f%%"
          % (label, len(rows), statistics.mean(rows),
             100 * sum(1 for x in rows if x > 0) / len(rows)))


sweep("当前 rr_min 2.5/2.0")
sweep("rr_min 2.5 → 2.0", rr_min_medium=2.0)
sweep("rr_min 2.5 → 1.5", rr_min_medium=1.5, rr_min_strong=1.5)
sweep("rr_min 2.5 → 1.0", rr_min_medium=1.0, rr_min_strong=1.0)
sweep("rr_min 2.5 → 0.5", rr_min_medium=0.5, rr_min_strong=0.5)
sweep("rr_min 2.6（顶到上限）", rr_min_medium=2.6, rr_min_strong=2.6)
sweep("scan_top_n 4 → 12", scan_top_n=12)
sweep("allow_weak_signals=True", allow_weak_signals=True, rr_min_weak=0.5)
store.close()
