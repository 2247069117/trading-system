#!/usr/bin/env python3
"""What would the LIVE system actually have traded, and was THAT negative?

The replay rig answers "what is the expectancy of every signal the templates emit". The
live system does not trade every signal. It trades a much narrower set, and the difference
matters because it is the only set whose expectancy determines whether this earns:

  * the regime gate SILENCES the Proposer in `choppy` (86% of hours) and disables template
    B there - so most rig samples are opportunities the live system never sees;
  * the Proposer picks from `scan_top_n` symbols and emits at most one proposal per cycle,
    which the Verifier can still reject (`review_gate`, `review_timeout`);
  * one position at a time (`canary_max_open_positions: 1`) - the rig happily scores five
    simultaneous same-direction candidates that live can only take one of;
  * `cooldown_seconds` blocks a same-symbol same-direction retry, and
    `stop_out_cooldown_seconds` blocks a symbol for 4h after a stop;
  * the friction gates reject entries whose geometry does not clear `max_friction_r`.

So this replays the SNAPSHOT STREAM in order, maintaining one open position at a time and
applying the same cooldowns the live gate applies, and reports the expectancy of what
survived. Read-only: reads snapshots, writes nothing, places nothing.

Caveat stated rather than hidden: the regime label here comes from `regime.classify` on 1H
candles (the gate's own function) and funding is the CURRENT rate, because the exchange
wrapper exposes no funding history. So a historical extreme-funding period would be
classified more permissively here than the live gate would have classified it.

Second caveat: when several candidates are available at the same instant this takes the
first chronologically, whereas the live Proposer picks one by judgement over its scan
window. Selection order is therefore modelled as arbitrary rather than as "best", so the
figure is a lower bound on what a well-chosen subset could do - not an estimate of it.
"""
from __future__ import annotations

import argparse
import calendar
import collections
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from common import Store, load_config                                  # noqa: E402
from market import signal                                              # noqa: E402
from regime import SEVERITY, classify, policy as regime_policy         # noqa: E402
from replay import _candidate, _simulate, policy_horizon               # noqa: E402
from strategy_registry import strategy_identity, strategy_key          # noqa: E402

CACHE = ROOT / "runtime" / "candle_cache"
HOUR = 3600
WAKE_LABELS = ("trending", "high_volatility")     # the historical label gate (superseded)

# `proposer_monitor` stopped gating on labels on 2026-09-21: it now wakes when the live
# policy still allows a candidate (see cron/proposer_monitor.py). This script keeps the
# LABEL filter so the number it produces keeps answering its original question — "what
# did gating on the regime label cost?" — but do not read it as today's gate.


def epoch(value):
    """ISO timestamp or epoch seconds -> epoch seconds.

    Exit legs carry a numeric `at` while snapshots carry an ISO `created_at`, and both
    reach this function, so it has to accept either rather than assume one shape.
    """
    if isinstance(value, (int, float)):
        return float(value)
    return calendar.timegm(time.strptime(str(value)[:19], "%Y-%m-%dT%H:%M:%S"))


def candles_for(exchange, symbol):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / ("1H-%s.json" % symbol.split("-")[0])
    if path.exists() and time.time() - path.stat().st_mtime < HOUR:
        return __import__("json").loads(path.read_text(encoding="utf-8"))
    rows = exchange.candles(symbol, "1H", 735)
    path.write_text(__import__("json").dumps(rows), encoding="utf-8")
    return rows


def label_timeline(exchange, policy, start, end, funding):
    series = {s: candles_for(exchange, s) for s in policy["reference_symbols"]}
    timeline = []
    for moment in range(int(start // HOUR) * HOUR, int(end) + 1, HOUR):
        labels = []
        for symbol in policy["reference_symbols"]:
            rows = [r for r in series[symbol] if int(r[0]) < moment * 1000]
            if len(rows) < 100:
                continue
            try:
                labels.append(classify(rows, funding.get(symbol, 0.0), policy, moment)["label"])
            except Exception:
                continue
        if labels:
            timeline.append((moment, max(labels, key=lambda x: SEVERITY[x])))
    return timeline


def label_at(timeline, when):
    best = None
    for moment, label in timeline:
        if moment <= when:
            best = label
        else:
            break
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top-n", type=int, default=None, help="default: config scan_top_n")
    ap.add_argument("--no-regime-filter", action="store_true",
                    help="ignore the choppy silence, to show what it costs or saves")
    ap.add_argument("--no-cooldowns", action="store_true")
    args = ap.parse_args()

    config = load_config()
    store = Store(ROOT)
    from okx import OKX
    exchange = OKX(config)

    version = config["strategy_version"]
    strategy = store.get("strategy", strategy_key(config["strategy_id"], version))
    strategy_hash = strategy_identity(strategy)
    policy = regime_policy(config)
    top_n = args.top_n or int(config.get("scan_top_n", 4))

    snapshots = sorted(store.all("snapshot"), key=lambda r: epoch(r["created_at"]))
    by_symbol = collections.defaultdict(list)
    for item in snapshots:
        by_symbol[item["symbol"]].append(item)
    stamps = [epoch(r["created_at"]) for r in snapshots]
    funding = {}
    for symbol in policy["reference_symbols"]:
        try:
            funding[symbol] = float(exchange.funding(symbol)["fundingRate"])
        except Exception:
            funding[symbol] = 0.0
    timeline = label_timeline(exchange, policy, min(stamps), max(stamps), funding)
    horizon = policy_horizon(config)

    print("=== 实盘口径回放（一次一仓 + regime 门 + cooldown）===")
    print("  scan_top_n=%d  cooldown=%ss  stop_out_cooldown=%ss  horizon=%d 点(%.1fh)"
          % (top_n, config.get("cooldown_seconds"), config.get("stop_out_cooldown_seconds"),
             horizon, horizon * 15 / 60))
    print("  唤醒标签（历史口径；2026-09-21 起 monitor 改为按政策候选唤醒）: %s%s" % (list(WAKE_LABELS),
                               "  [已禁用——测 regime 门的机会成本]" if args.no_regime_filter else ""))
    print("  cooldown: %s" % ("已禁用" if args.no_cooldowns else "生效"))
    print()

    # Walk the timeline. At each snapshot slot, decide which symbols the live system would
    # have been looking at, then take the best candidate it could have proposed.
    events = []
    for symbol, items in by_symbol.items():
        for index, current in enumerate(items):
            future = items[index + 1:index + 1 + horizon]
            if not future:
                continue
            at = epoch(current["created_at"])
            label = label_at(timeline, at)
            if label is None:
                continue
            for direction in ("long", "short"):
                for condition in "ABC":
                    if signal(current, direction, condition)["strength"] in ("none", "weak"):
                        continue
                    cand = _candidate(current, direction, condition, config["strategy_id"],
                                      version, config["feature_version"], strategy_hash, config)
                    if not cand:
                        continue
                    result = _simulate(cand, future, config)
                    events.append({"at": at, "symbol": symbol, "direction": direction,
                                   "condition": condition, "label": label,
                                   "close": epoch(result["exit_legs"][-1]["at"]),
                                   "r": result["net_pnl"],
                                   "reason": result["exit_reason"],
                                   "strength": cand["signal_strength"]})
    events.sort(key=lambda e: (e["at"], e["symbol"]))

    # Simulate the live scheduler: one position, cooldowns, regime filter.
    rank = {"strong": 0, "medium": 1, "weak": 2}
    taken, busy_until, last_stop = [], None, {}
    last_symbol_direction = {}
    skipped_regime = 0
    for event in events:
        if not args.no_regime_filter and event["label"] not in WAKE_LABELS:
            skipped_regime += 1
            continue
        if busy_until is not None and event["at"] < busy_until:
            continue
        if not args.no_cooldowns:
            stopped = last_stop.get(event["symbol"])
            if stopped is not None and event["at"] - stopped < config.get("stop_out_cooldown_seconds", 14400):
                continue
            key = (event["symbol"], event["direction"])
            previous = last_symbol_direction.get(key)
            if previous is not None and event["at"] - previous < config.get("cooldown_seconds", 1800):
                continue
        taken.append(event)
        busy_until = event["close"]
        last_symbol_direction[(event["symbol"], event["direction"])] = event["at"]
        if event["reason"] == "stop_loss":
            last_stop[event["symbol"]] = event["close"]

    print("  全部候选（回放口径）: %d 条" % len(events))
    print("  被 regime 门拦掉: %d 条（%.1f%%）" % (skipped_regime, 100 * skipped_regime / len(events)))
    print("  **实盘实际会开仓: %d 笔**" % len(taken))
    print()
    if not taken:
        print("  没有一笔会被开仓 —— 这个子集是空的。")
        return 0
    rs = [e["r"] for e in taken]
    mean = statistics.mean(rs)
    se = statistics.stdev(rs) / (len(rs) ** 0.5) if len(rs) > 1 else float("nan")
    wins = [x for x in rs if x > 0]
    losses = [abs(x) for x in rs if x <= 0]
    print("=== 这个子集的成绩 ===")
    print("  期望 %+.4f R   中位 %+.4f R   sd %.3f" % (mean, statistics.median(rs), statistics.stdev(rs)))
    print("  胜率 %.1f%% (%d/%d)   平均盈 %+.3f R   平均亏 %+.3f R"
          % (100 * len(wins) / len(rs), len(wins), len(rs),
             statistics.mean(wins) if wins else 0, -statistics.mean(losses) if losses else 0))
    if len(rs) > 2:
        lo, hi = mean - 1.96 * se, mean + 1.96 * se
        print("  95%% CI: [%+.4f, %+.4f] R  → %s"
              % (lo, hi, "**含 0，无法判定**" if lo < 0 < hi else
                 "显著为正" if lo > 0 else "显著为负"))
    print("  合计 %+.2f R" % sum(rs))
    print()
    print("  离场构成:", dict(collections.Counter(e["reason"] for e in taken)))
    print("  模板构成:", dict(collections.Counter(e["condition"] for e in taken)))
    print("  标的构成:", dict(collections.Counter(e["symbol"].split("-")[0] for e in taken)))
    print("  regime 构成:", dict(collections.Counter(e["label"] for e in taken)))
    print()
    print("  逐笔:", " ".join("%+.2f" % x for x in rs))
    print()
    print("=== 对照：回放口径的全部候选（含实盘不做的）===")
    allr = [e["r"] for e in events]
    print("  期望 %+.4f R (n=%d)   胜率 %.1f%%"
          % (statistics.mean(allr), len(allr), 100 * sum(1 for x in allr if x > 0) / len(allr)))
    print("  → 实盘子集与全体相差 %+.4f R" % (mean - statistics.mean(allr)))
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
