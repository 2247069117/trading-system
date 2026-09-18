#!/usr/bin/env python3
"""Is the choppy silence still justified under the NEW geometry?

`proposer_monitor.py` silences the Proposer whenever the market label is `choppy`, and
the stated reason (written 2026-09-10, alongside the grid split) is a measured one:

    "choppy 时 Proposer 静默：B 模板已被 regime 门卫禁用，A/C 在震荡市历史全熔断，
     唤醒只会烧 token + 推 no_signal"

That conclusion was reached under the OLD evidence model, where the replay rig used its own
literals (1.5*ATR stop, 2.5R/3.5R targets) and `rr_min` was unreachable. Route B changed
what the rig simulates: the stop is now `max(stop_atr_mult*ATR, friction floor)` and the
targets are policy R multiples, so a template that "全熔断" under a 3.5R target may behave
differently at 3.0R, or when the friction floor is what sets the stop.

This measures the claim directly instead of inheriting it. Each sealed snapshot is
classified by the SAME market-level label the gate uses (worst-of BTC/ETH), then replayed
through `replay._simulate` at the current policy, and the results are grouped by label and
by template. If choppy is as bad as the note says, the numbers will show it; if route B
moved it, that is the finding.

Read-only: reads snapshots, writes nothing, places nothing.
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, digest, load_config, derived_levels  # noqa: E402
from market import signal  # noqa: E402
from replay import _candidate, _simulate, policy_horizon  # noqa: E402
from strategy_registry import strategy_identity, strategy_key  # noqa: E402

SEVERITY = {"choppy": 0, "trending": 1, "high_volatility": 2}


def label_for(at, timeline):
    """The market-level label in force at `at`, from stored regime records."""
    best = None
    for stamp, label in timeline:
        if stamp <= at:
            best = label
        else:
            break
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy-version", default=None, help="default: policy's own version")
    ap.add_argument("--limit", type=int, default=0, help="cap snapshots (0 = all)")
    args = ap.parse_args()

    config = load_config()
    version = args.strategy_version or config["strategy_version"]
    store = Store(ROOT)

    strategy = store.get("strategy", strategy_key(config["strategy_id"], version))
    if not strategy:
        print("version %s is not registered" % version)
        return 1
    print("=== 检验对象 ===")
    print("  strategy_version = %s" % version)
    print("  policy_hash 匹配 = %s" % (strategy["policy_hash"] == digest(config)))
    levels_policy = {k: config.get(k) for k in ("stop_atr_mult", "tp1_r_mult", "tp2_r_mult")}
    print("  geometry = %s" % json.dumps(levels_policy))
    if strategy["policy_hash"] != digest(config):
        print("  !! policy_hash 不匹配，_candidate 会用当前政策算几何（这就是新几何）")

    # --- regime timeline (market-level, from stored records) -----------------
    timeline = []
    for row in store.all("regime"):
        label = row.get("label")
        at = row.get("created_at")
        if label and at:
            timeline.append((at, label))
    timeline.sort()
    print("\n  stored regime 记录 %d 条（%s .. %s）"
          % (len(timeline), timeline[0][0][:19] if timeline else "-",
             timeline[-1][0][:19] if timeline else "-"))

    # The stored record is a single latest snapshot, so a per-snapshot label has to be
    # derived from the snapshot's own features. Use the same rule regime.classify applies:
    # worst-of the reference symbols by atr_rank / trend slope.
    snapshots = sorted(store.all("snapshot"), key=lambda r: r.get("created_at") or "")
    if args.limit:
        snapshots = snapshots[-args.limit:]
    by_symbol = collections.defaultdict(list)
    for item in snapshots:
        by_symbol[item["symbol"]].append(item)
    print("  snapshots %d 条，覆盖 %d 个标的" % (len(snapshots), len(by_symbol)))

    # label each snapshot's timestamp by the reference symbols at that time
    refs = ("BTC-USDT-SWAP", "ETH-USDT-SWAP")
    stamps = {}
    for inst in refs:
        for item in by_symbol.get(inst, []):
            stamps[(item["symbol"], item["created_at"])] = item

    def snapshot_label(item):
        """Worst-of the reference labels observed at the same timestamp."""
        at = item["created_at"]
        labels = []
        for inst in refs:
            ref = stamps.get((inst, at))
            if not ref:
                continue
            f = ref["features"]
            p95 = f.get("atr_p95") or 0
            rank = (f["atr"] / p95) if p95 else 0.0
            slope = abs(f.get("trend_slope_pct") or 0.0)
            if rank >= 0.9:
                labels.append("high_volatility")
            elif slope >= 0.02:
                labels.append("trending")
            else:
                labels.append("choppy")
        if not labels:
            return None
        return max(labels, key=lambda x: SEVERITY[x])

    horizon = policy_horizon(config)
    print("  horizon = %d snapshots (%.1f 小时)" % (horizon, horizon * 15 / 60))

    strategy_hash = strategy_identity(strategy)
    buckets = collections.defaultdict(lambda: {"n": 0, "wins": 0, "sum_r": 0.0, "rs": []})
    total = 0
    for symbol, items in sorted(by_symbol.items()):
        for index, current in enumerate(items):
            label = snapshot_label(current)
            if label is None:
                continue
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    strong = signal(current, direction, condition)["strength"]
                    if strong in ("none", "weak"):
                        continue
                    for candidate_config, tag in ((None, "OLD-rig"), (config, "NEW-geom")):
                        if candidate_config is None:
                            continue          # only measure under the current policy
                        cand = _candidate(current, direction, condition, config["strategy_id"],
                                          version, config["feature_version"], strategy_hash,
                                          candidate_config)
                        if not cand:
                            continue
                        result = _simulate(cand, future, candidate_config)
                        # Normalise to R so templates with different stop distances are
                        # comparable: R = the policy stop distance, in price units.
                        risk = derived_levels(cand["entry"], current["features"]["atr"],
                                              cand["direction"], candidate_config)["risk"]
                        # quantity basis: the rig sizes from the risk budget, so the
                        # per-R value is net_pnl divided by (R * quantity). Derive the
                        # quantity from the first exit leg rather than assuming.
                        legs = result.get("exit_legs") or []
                        qty = sum(l["quantity"] for l in legs)
                        if not qty or not risk:
                            continue
                        r = result["net_pnl"] / (risk * qty)
                        key = (label, condition)
                        buckets[key]["n"] += 1
                        buckets[key]["rs"].append(r)
                        buckets[key]["sum_r"] += r
                        if r > 0:
                            buckets[key]["wins"] += 1
                        total += 1

    print("\n=== 按 market label × 模板 分组（净 R，已扣费）===")
    print("  %-16s %-4s %-7s %-9s %-9s %-9s %s" % (
        "label", "tpl", "n", "mean R", "median", "win%", "评注"))
    for label in ("choppy", "trending", "high_volatility"):
        for tpl in "ABC":
            b = buckets.get((label, tpl))
            if not b or not b["n"]:
                continue
            mean = b["sum_r"] / b["n"]
            med = statistics.median(b["rs"])
            win = 100 * b["wins"] / b["n"]
            note = ""
            if label == "choppy":
                note = "← 被静默" if tpl == "B" else "← 静默决策的关键"
            print("  %-16s %-4s %-7d %+9.4f %+9.4f %-9.1f %s"
                  % (label, tpl, b["n"], mean, med, win, note))
    print("\n  合计样本 %d" % total)

    print("\n=== choppy 期 A/C 的显著性（对比全样本）===")
    for tpl in ("A", "C"):
        ch = buckets.get(("choppy", tpl))
        allr = []
        for label in ("choppy", "trending", "high_volatility"):
            b = buckets.get((label, tpl))
            if b:
                allr.extend(b["rs"])
        if not ch or not ch["n"] or len(allr) <= ch["n"]:
            continue
        choppy_mean = ch["sum_r"] / ch["n"]
        rest = [r for label in ("trending", "high_volatility")
                for r in (buckets.get((label, tpl)) or {}).get("rs", [])]
        if len(rest) < 2:
            continue
        diff = choppy_mean - statistics.mean(rest)
        sd_c = statistics.stdev(ch["rs"]) if ch["n"] > 1 else 0
        sd_r = statistics.stdev(rest) if len(rest) > 1 else 0
        se = ((sd_c ** 2 / ch["n"]) + (sd_r ** 2 / len(rest))) ** 0.5
        t = diff / se if se else float("nan")
        print("  模板 %s: choppy mean %+.4f (n=%d) vs 其他 %+.4f (n=%d)  diff %+.4f  t=%.2f"
              % (tpl, choppy_mean, ch["n"], statistics.mean(rest), len(rest), diff, t))
        print("         → %s" % ("差异不显著：静默缺少证据支持"
                                 if abs(t) < 2 else
                                 "差异显著：静默有数据支持" if t < 0 else
                                 "choppy 反而更好（静默方向是错的）"))
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())