#!/usr/bin/env python3
"""Do any of the three entry templates have an edge on its own?

Everything measured so far was conditional on something else - "expectancy under regime
choppy", "expectancy of the live subset", "expectancy after changing the exit geometry".
Those answered "which slice / which setting", not the prior question: is there a signal
here at all. The templates are hardcoded in `market.signal` and are NOT reachable by any
config key (the Strategist's 29 tunables contain nothing that touches `rsi_1h`, `macd_dif`,
`volume_4h_ratio`, `condition` or `strength`), so no LLM proposal has ever tested them and
none can. This measures each one directly.

Four corrections applied, each of which changed a conclusion earlier in this work:

  * R, not price moves - model 6 makes `net_pnl` a multiple of what was risked, so a 2600U
    symbol and a 1.4U symbol are comparable.
  * Cluster bootstrap by hour - the rig emits one sample per snapshot per direction per
    template, so a single move produces dozens of near-identical samples. Hourly clustering
    is what turned "C is +0.76R, t=2.31, significant" into t=0.24, not significant.
  * Exit-reason breakdown - 37% of samples end on the replay window, not a real exit.
  * Gross vs cost split - says whether a negative expectancy is a bad signal or a signal
    eaten by fees.

Read-only: reads snapshots, writes nothing, places nothing.
"""
from __future__ import annotations

import argparse
import calendar
import collections
import math
import random
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, load_config                                # noqa: E402
from market import signal                                            # noqa: E402
from replay import _candidate, _simulate, policy_horizon             # noqa: E402
from strategy_registry import strategy_identity, strategy_key        # noqa: E402


def epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    return calendar.timegm(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))


def collect(config, store, strategy_hash):
    """Every candidate the rig can build, with its outcome, keyed by template."""
    horizon = policy_horizon(config)
    by_symbol = collections.defaultdict(list)
    for item in store.all("snapshot"):
        by_symbol[item["symbol"]].append(item)
    rows = []
    for symbol, items in by_symbol.items():
        items.sort(key=lambda r: epoch(r["created_at"]))
        for index, current in enumerate(items):
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    evidence = signal(current, direction, condition)
                    if evidence["strength"] in ("none", "weak"):
                        continue
                    cand = _candidate(current, direction, condition, config["strategy_id"],
                                      config["strategy_version"], config["feature_version"],
                                      strategy_hash, config)
                    if not cand:
                        continue
                    result = _simulate(cand, future, config)
                    rows.append({"condition": condition, "direction": direction,
                                 "symbol": symbol, "strength": cand["signal_strength"],
                                 "at": epoch(current["created_at"]),
                                 "close": epoch(result["exit_legs"][-1]["at"]),
                                 "r": result["net_pnl"], "gross": result["gross_pnl"],
                                 "cost": result["costs"], "reason": result["exit_reason"]})
    return rows


def cluster_bootstrap(rows, key="at", draws=4000, seed=3):
    """95% CI of the mean, resampling HOURS rather than samples.

    Samples within an hour are near-duplicates of one market move, so resampling them
    individually understates the interval by roughly the square root of the cluster size.
    """
    buckets = collections.defaultdict(list)
    for row in rows:
        buckets[int(row[key] // 3600)].append(row["r"])
    keys = list(buckets)
    if len(keys) < 5:
        return None
    random.seed(seed)
    means = []
    for _ in range(draws):
        picked = [random.choice(keys) for _ in keys]
        values = [v for k in picked for v in buckets[k]]
        means.append(statistics.mean(values))
    means.sort()
    lo, hi = means[int(0.025 * draws)], means[int(0.975 * draws)]
    return {"lo": lo, "hi": hi, "clusters": len(keys), "inflation": len(rows) / len(keys)}


def one_at_a_time(rows):
    """Take trades sequentially with a single position, as live does."""
    taken, busy = [], None
    for row in sorted(rows, key=lambda r: r["at"]):
        if busy is None or row["at"] >= busy:
            taken.append(row)
            busy = row["close"]
    return taken


def report(label, rows, indent="  "):
    if not rows:
        print("%s%-22s 无样本" % (indent, label))
        return None
    rs = [r["r"] for r in rows]
    mean = statistics.mean(rs)
    wins = [x for x in rs if x > 0]
    losses = [abs(x) for x in rs if x <= 0]
    boot = cluster_bootstrap(rows)
    ci = ("[%+.3f, %+.3f]" % (boot["lo"], boot["hi"])) if boot else "n/a"
    verdict = ""
    if boot:
        verdict = ("**正**" if boot["lo"] > 0 else "**负**" if boot["hi"] < 0 else "含 0")
    print("%s%-22s n=%-6d mean %+7.4f R  胜率 %4.1f%%  簇自举CI %-20s %s"
          % (indent, label, len(rs), mean, 100 * len(wins) / len(rs), ci, verdict))
    return {"n": len(rs), "mean": mean, "ci": boot,
            "avg_win": statistics.mean(wins) if wins else 0.0,
            "avg_loss": statistics.mean(losses) if losses else 0.0,
            "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--detail", action="store_true", help="per symbol / strength / exit")
    args = ap.parse_args()

    config = load_config()
    store = Store(ROOT)
    version = config["strategy_version"]
    strategy = store.get("strategy", strategy_key(config["strategy_id"], version))
    if not strategy:
        print("version %s is not registered" % version)
        return 1
    strategy_hash = strategy_identity(strategy)

    rows = collect(config, store, strategy_hash)
    span = (max(r["at"] for r in rows) - min(r["at"] for r in rows)) / 86400
    print("=== 测量对象 ===")
    print("  strategy_version = %s   单位 = R（model 6）" % version)
    print("  候选样本 %d 条   跨度 %.1f 天   标的 %d 个"
          % (len(rows), span, len({r["symbol"] for r in rows})))
    print("  模板定义 = market.signal（硬编码；29 个可调键里没有任何一项触及它）")

    print()
    print("=== 一、按模板：裸期望（回放口径）===")
    for condition in "ABC":
        subset = [r for r in rows if r["condition"] == condition]
        report("模板 %s" % condition, subset)

    print()
    print("=== 二、按模板：实盘口径（一次一仓）===")
    for condition in "ABC":
        subset = one_at_a_time([r for r in rows if r["condition"] == condition])
        report("模板 %s" % condition, subset)

    print()
    print("=== 三、按模板 × 方向（模板对多空的判定条件不同）===")
    for condition in "ABC":
        for direction in ("long", "short"):
            subset = [r for r in rows if r["condition"] == condition and r["direction"] == direction]
            report("模板 %s / %s" % (condition, direction), subset, indent="    ")

    print()
    print("=== 四、毛额 vs 成本（负期望是「信号差」还是「被费用吃掉」）===")
    print("  %-8s %-6s %-11s %-11s %-11s %s" % ("模板", "n", "毛额 mean", "成本 mean", "净额 mean", "成本占比"))
    for condition in "ABC":
        subset = [r for r in rows if r["condition"] == condition]
        if not subset:
            continue
        g = statistics.mean(r["gross"] for r in subset)
        c = statistics.mean(r["cost"] for r in subset)
        n = statistics.mean(r["r"] for r in subset)
        print("  %-8s %-6d %+11.4f %+11.4f %+11.4f %.0f%%"
              % (condition, len(subset), g, c, n, 100 * abs(c) / abs(g) if g else 0))

    if args.detail:
        print()
        print("=== 五、按离场方式（horizon = 窗口截断，非真实离场）===")
        for condition in "ABC":
            subset = [r for r in rows if r["condition"] == condition]
            counts = collections.Counter(r["reason"] for r in subset)
            print("  模板 %s: %s" % (condition, dict(counts.most_common())))
        print()
        print("=== 六、按标的 ===")
        for condition in "ABC":
            subset = [r for r in rows if r["condition"] == condition]
            groups = collections.defaultdict(list)
            for r in subset:
                groups[r["symbol"].split("-")[0]].append(r["r"])
            parts = ["%s %+.3f(n=%d)" % (k, statistics.mean(v), len(v))
                     for k, v in sorted(groups.items(), key=lambda x: -len(x[1]))]
            print("  模板 %s: %s" % (condition, "  ".join(parts)))
        print()
        print("=== 七、按信号强度（门只放 strong/medium）===")
        for condition in "ABC":
            for strength in ("strong", "medium"):
                subset = [r for r in rows
                          if r["condition"] == condition and r["strength"] == strength]
                report("模板 %s / %s" % (condition, strength), subset, indent="    ")

    print()
    print("=== 八、三个模板合起来（若都不成立，这是上界）===")
    report("全部候选", rows)
    report("一次一仓", one_at_a_time(rows))
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
