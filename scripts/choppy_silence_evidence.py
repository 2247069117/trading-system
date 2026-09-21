#!/usr/bin/env python3
"""Is the choppy silence justified? Measured with the GATE'S OWN labeler.

`proposer_monitor.py` used to silence the Proposer whenever the market-level label was
`choppy`, citing a measurement. **That gate was replaced on 2026-09-21** (it now wakes on
"the live policy still allows a candidate"; see `cron/proposer_monitor.py`), so the numbers
this script produces now describe the *label rule's* cost, not today's gate. A first attempt
at that measurement re-implemented the labelling rule
inside this script and got three things wrong. This rewrite removes the copy rather than
improving it:

  1. It wrote `SEVERITY = {"choppy": 0, "trending": 1, ...}`. The gate's order is
     `{"trending": 0, "choppy": 1, "high_volatility": 2}` - choppy OUTRANKS trending, so
     BTC-choppy + ETH-trending combines to CHOPPY. Reversed, the combination picks the
     wrong label.
  2. It read `snapshot["features"]["trend_slope_pct"]`. That key DOES NOT EXIST in a
     snapshot (the features are atr/atr_p95/rsi_*/macd_*/wick/volume/closed_*/high_*_7d),
     so `f.get(...) or 0.0` gave slope 0, `abs(slope) >= 0.02` was never true, and the
     labeler could not emit `trending` AT ALL. The "trending/high_volatility" figure it
     printed was high_volatility only, on 15 samples.
  3. It approximated `atr_rank` as `atr / atr_p95`. The gate computes an empirical
     percentile, `sum(1 for v in window if v <= current) / len(window)`, over 336 hourly
     ATRs. A ratio against one stored percentile is not that statistic.

Every label below now comes from `regime.classify` on real 1H candles, combined by
`regime.SEVERITY` - the same code path `regime.assess` runs in production. If the gate's rule
changes, this measurement changes with it; a copy would have silently kept reporting the old
rule, which is precisely what happened.

Known approximation, stated rather than hidden: `regime.classify` also returns
`high_volatility` when `|funding| >= funding_extreme_pct`, and the exchange wrapper exposes
only the CURRENT funding rate, not history. Today's rates (BTC +0.0063%, ETH +0.0100%) sit
two orders of magnitude below the 0.10% threshold, so funding is taken as non-binding here -
but a historical period of extreme funding would be labelled `trending`/`choppy` by this tool
where the gate said `high_volatility`.

Read-only: reads candles, writes nothing, places nothing.
"""
from __future__ import annotations

import argparse
import calendar
import collections
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, digest, load_config                          # noqa: E402
from market import signal                                              # noqa: E402
from regime import SEVERITY, classify, policy as regime_policy         # noqa: E402
from replay import _candidate, _simulate, policy_horizon               # noqa: E402
from strategy_registry import strategy_identity, strategy_key          # noqa: E402

CACHE = ROOT / "runtime" / "candle_cache"
HOUR = 3600


def candles_for(exchange, symbol):
    """The gate's own read: 735 bars of 1H, cached for an hour on disk."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / ("1H-%s.json" % symbol.split("-")[0])
    if path.exists() and time.time() - path.stat().st_mtime < HOUR:
        return json.loads(path.read_text(encoding="utf-8"))
    rows = exchange.candles(symbol, "1H", 735)
    path.write_text(json.dumps(rows), encoding="utf-8")
    return rows


def label_timeline(exchange, current_policy, start, end, funding):
    """The market-level label at each hour boundary, computed the gate's way.

    A 1H label can only change when a 1H bar closes, so one evaluation per boundary is
    enough and lets a snapshot reuse it. `classify` is given the bars confirmed strictly
    before the boundary, which is what a live assessment at that instant would see.
    """
    symbols = current_policy["reference_symbols"]
    series = {symbol: candles_for(exchange, symbol) for symbol in symbols}
    timeline = []
    for moment in range(int(start // HOUR) * HOUR, int(end) + 1, HOUR):
        labels = []
        for symbol in symbols:
            rows = [row for row in series[symbol] if int(row[0]) < moment * 1000]
            if len(rows) < 100:
                continue
            try:
                labels.append(classify(rows, funding.get(symbol, 0.0),
                                       current_policy, moment)["label"])
            except Exception:
                continue
        if labels:
            timeline.append((moment, max(labels, key=lambda item: SEVERITY[item])))
    return timeline


def label_at(timeline, when):
    best = None
    for moment, label in timeline:
        if moment <= when:
            best = label
        else:
            break
    return best


def epoch(stamp):
    """UTC timestamp string -> epoch seconds, independent of the host's timezone."""
    return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy-version", default=None)
    args = ap.parse_args()

    config = load_config()
    version = args.strategy_version or config["strategy_version"]
    store = Store(ROOT)
    from okx import OKX
    exchange = OKX(config)

    strategy = store.get("strategy", strategy_key(config["strategy_id"], version))
    if not strategy:
        print("version %s is not registered" % version)
        return 1
    current_policy = regime_policy(config)
    print("=== 检验对象 ===")
    print("  strategy_version = %s" % version)
    print("  policy_hash 匹配 = %s" % (strategy["policy_hash"] == digest(config)))
    print("  geometry = %s" % json.dumps({k: config.get(k) for k in
                                          ("stop_atr_mult", "tp1_r_mult", "tp2_r_mult")}))
    print("  labeler  = regime.classify（门自己的函数；本脚本不再持有副本）")
    print("  SEVERITY = %s" % json.dumps(SEVERITY))

    snapshots = sorted(store.all("snapshot"), key=lambda row: row.get("created_at") or "")
    by_symbol = collections.defaultdict(list)
    for item in snapshots:
        by_symbol[item["symbol"]].append(item)
    stamps = [epoch(row["created_at"]) for row in snapshots if row.get("created_at")]
    start, end = min(stamps), max(stamps)
    print("  snapshots %d 条 / %d 个标的 / %s .. %s"
          % (len(snapshots), len(by_symbol),
             time.strftime("%m-%d %H:%M", time.gmtime(start)),
             time.strftime("%m-%d %H:%M", time.gmtime(end))))

    funding = {}
    for symbol in current_policy["reference_symbols"]:
        try:
            funding[symbol] = float(exchange.funding(symbol)["fundingRate"])
        except Exception:
            funding[symbol] = 0.0
    timeline = label_timeline(exchange, current_policy, start, end, funding)
    print("\n=== 市场级标签时间线（小时级，%d 个评估点）===" % len(timeline))
    print("  funding（当前值代入，非历史）: %s"
          % json.dumps({k: "%.5f%%" % (v * 100) for k, v in funding.items()}))
    counts = collections.Counter(label for _, label in timeline)
    for label, count in counts.most_common():
        print("  %-16s %4d 小时  %5.1f%%" % (label, count, 100 * count / len(timeline)))
    runs, previous, length = [], None, 0
    for _, label in timeline:
        if label == previous:
            length += 1
        else:
            if previous:
                runs.append((previous, length))
            previous, length = label, 1
    if previous:
        runs.append((previous, length))
    choppy_runs = [n for label, n in runs if label == "choppy"]
    if choppy_runs:
        print("  choppy 连续段: %d 段，中位 %d 小时，最长 %d 小时"
              % (len(choppy_runs), int(statistics.median(choppy_runs)), max(choppy_runs)))

    horizon = policy_horizon(config)
    print("  horizon = %d snapshots (%.1f 小时)" % (horizon, horizon * 15 / 60))

    strategy_hash = strategy_identity(strategy)
    mixed = collections.defaultdict(lambda: {"n": 0, "wins": 0, "rs": []})
    pure = collections.defaultdict(lambda: {"n": 0, "wins": 0, "rs": []})
    for symbol, items in sorted(by_symbol.items()):
        for index, current in enumerate(items):
            label = label_at(timeline, epoch(current["created_at"]))
            if label is None:
                continue
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            contained = all(label_at(timeline, epoch(point["created_at"])) == label
                            for point in future)
            for direction in ("long", "short"):
                for condition in "ABC":
                    if signal(current, direction, condition)["strength"] in ("none", "weak"):
                        continue
                    cand = _candidate(current, direction, condition, config["strategy_id"],
                                      version, config["feature_version"], strategy_hash, config)
                    if not cand:
                        continue
                    result = _simulate(cand, future, config)
                    # `net_pnl` is ALREADY in R (see `replay._simulation_result`, model 6):
                    # the rig divides by the risk distance, the same normalisation live
                    # applies via its fixed risk budget. Dividing by (risk * quantity) here
                    # as well would normalise twice and silently understate every figure.
                    value = result["net_pnl"]
                    targets = [mixed[(label, condition)]]
                    if contained:
                        targets.append(pure[(label, condition)])
                    for bucket in targets:
                        bucket["n"] += 1
                        bucket["rs"].append(value)
                        bucket["wins"] += 1 if value > 0 else 0

    def table(title, source):
        print("\n=== %s ===" % title)
        print("  %-16s %-4s %-6s %-11s %-11s %-8s %s"
              % ("label", "tpl", "n", "mean R", "median", "win%", ""))
        for label in ("choppy", "trending", "high_volatility"):
            for tpl in "ABC":
                bucket = source.get((label, tpl))
                if not bucket or not bucket["n"]:
                    continue
                print("  %-16s %-4s %-6d %+11.4f %+11.4f %-8.1f %s"
                      % (label, tpl, bucket["n"], statistics.mean(bucket["rs"]),
                         statistics.median(bucket["rs"]),
                         100 * bucket["wins"] / bucket["n"],
                         "← 被静默" if label == "choppy" else ""))

    table("按 market label × 模板（净 R，已扣费）", mixed)
    table("纯净版：开仓到离场全程同一 label", pure)

    print("\n=== choppy 期 vs 其他（显著性）===")
    for tpl in "ABC":
        choppy = mixed.get(("choppy", tpl))
        rest = [r for label in ("trending", "high_volatility")
                for r in (mixed.get((label, tpl)) or {}).get("rs", [])]
        if not choppy or choppy["n"] < 3 or len(rest) < 3:
            print("  模板 %s: 样本不足（choppy n=%s / 其他 n=%d）"
                  % (tpl, (choppy or {}).get("n", 0), len(rest)))
            continue
        diff = statistics.mean(choppy["rs"]) - statistics.mean(rest)
        se = ((statistics.stdev(choppy["rs"]) ** 2 / choppy["n"])
              + (statistics.stdev(rest) ** 2 / len(rest))) ** 0.5
        t = diff / se if se else float("nan")
        print("  模板 %s: choppy %+.4f (n=%d) vs 其他 %+.4f (n=%d)  diff %+.4f  t=%.2f"
              % (tpl, statistics.mean(choppy["rs"]), choppy["n"],
                 statistics.mean(rest), len(rest), diff, t))
        print("           → %s" % ("差异不显著：静默缺少证据支持" if abs(t) < 2 else
                                   "差异显著（choppy 更差）：静默有数据支持" if t < 0 else
                                   "choppy 反而更好：静默方向是错的"))
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())