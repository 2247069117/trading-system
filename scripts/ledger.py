#!/usr/bin/env python3
"""Reconcile the exchange's own bills against the locally settled trade results.

Local PnL is a derived number: fills are grouped, scaled by the contract value and
merged with fees and funding. A defect in that derivation is invisible from inside
the system, because every reader consults the same local figure — issue #23 scaled
two trades by 100x in opposite directions and nothing flagged it. This check reads
the account bills, the exchange's own record, and reports the difference, so an
accounting regression surfaces as drift instead of as a plausible equity curve.

Two details learned from the live endpoint (issue #25):
  * the bills endpoint pages by `billId`, so no timestamp filter is passed to it —
    rows are filtered by `ts` here;
  * funding lives in the `pnl` field of type-8 bills (`balChg` is 0 on newer rows).

`--set-since` pins the comparison start in the store (not in config, whose digest is
`policy_hash`), so a locally booked history that legitimately lacks older trades is
not reported as drift forever.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from alert import emit
from common import Store, canonical, load_config, utcnow

PAGE_LIMIT = 100
DEFAULT_WINDOW_DAYS = 7
DEFAULT_TOLERANCE = 0.02


def _amount(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def epoch_ms(value):
    """Milliseconds for an ISO timestamp, an epoch number or an epoch string."""
    if value in (None, ""):
        return 0
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number * 1000) if abs(number) < 1e11 else int(number)
    text = str(value).replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def window_start(store, now_ms=None, window_days=None, since=None):
    """Compared window start: the later of the stored anchor and the rolling window.

    The anchor lives in the store rather than in config: `policy_hash` is the digest
    of config, so an operational knob placed there reads as a strategy change and
    trips preflight (it did).
    """
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    days = float(window_days if window_days is not None else DEFAULT_WINDOW_DAYS)
    rolling = int(now_ms - days * 86400_000)
    if since is not None:
        anchor = epoch_ms(since)
    else:
        anchor = epoch_ms((store.get("ledger", "since") or {}).get("since"))
    return max(rolling, anchor) if anchor else rolling


def set_anchor(store, since):
    """Pin the comparison start, so a book that never held older trades is not drift."""
    store.put("ledger", "since", {"since": since, "at": utcnow()})
    return store.get("ledger", "since") or {}


def exchange_totals(exchange, since_ms, page_limit=PAGE_LIMIT):
    """Trade PnL, fees and funding the exchange's own bills report in the window."""
    rows = exchange.bills(None, limit=page_limit)
    realized = fees = funding = 0.0
    trades = 0
    for row in rows:
        if int(row.get("ts") or 0) < since_ms:
            continue
        kind = str(row.get("type"))
        if kind == "2":
            trades += 1
            realized += _amount(row.get("pnl"))
            fees += _amount(row.get("fee")) + _amount(row.get("fundingFee"))
        elif kind == "8":
            funding += _amount(row.get("pnl")) or _amount(row.get("balChg"))
    oldest = min((int(row.get("ts") or 0) for row in rows), default=0)
    truncated = len(rows) >= page_limit and oldest > since_ms
    return {"bills": trades, "realized": realized, "fees": fees, "funding": funding,
            "total": realized + fees + funding, "truncated": truncated}


def local_totals(store, since_ms):
    """Settled net PnL in the window, ignoring equity-delta estimates."""
    total = 0.0
    trades = 0
    for result in store.all("trade_result"):
        if result.get("estimated"):
            continue
        if epoch_ms(result.get("closed_at")) < since_ms:
            continue
        trades += 1
        total += _amount(result.get("net_pnl"))
    return {"trades": trades, "total": total}


def check(store, exchange, config, window_days=None, tolerance=None, since=None, now_ms=None):
    tolerance = float(tolerance if tolerance is not None else config.get("ledger_drift_tolerance", DEFAULT_TOLERANCE))
    since_ms = window_start(store, now_ms=now_ms, window_days=window_days, since=since)
    exchange_side = exchange_totals(exchange, since_ms)
    local_side = local_totals(store, since_ms)
    drift = exchange_side["total"] - local_side["total"]
    report = {"schema_version": 1, "checked_at": utcnow(), "since_ms": since_ms,
              "since": datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc).isoformat(),
              "tolerance": tolerance, "exchange": exchange_side, "local": local_side,
              "drift": drift, "severity": "ok", "ok": True}
    if exchange_side["truncated"]:
        report.update({"severity": "unknown", "ok": False,
                       "note": "bill page cap reached; the window is not fully covered"})
    elif abs(drift) > tolerance:
        report.update({"severity": "critical" if abs(drift) > tolerance * 10 else "warning", "ok": False})
    store.event("ledger_check", report)
    if not report["ok"] and report["severity"] != "unknown":
        emit(store, report["severity"], "ledger_drift",
             f"本地结算与交易所账单相差 {drift:+.4f} USDT（自 {report['since'][:10]} 起）",
             {"drift": drift, "tolerance": tolerance, "exchange": exchange_side, "local": local_side})
    return report


def main():
    parser = argparse.ArgumentParser(description="对账：交易所账单 vs 本地结算")
    parser.add_argument("--window-days", type=float, help="滚动窗口天数（默认 7）")
    parser.add_argument("--tolerance", type=float, help="允许漂移的绝对值（USDT）")
    parser.add_argument("--since", help="ISO 起点，本次运行临时覆盖锚点")
    parser.add_argument("--set-since", help="把 ISO 起点写进 store 作为长期锚点")
    parser.add_argument("--json", action="store_true")
    arguments = parser.parse_args()
    config = load_config()
    store = Store()
    try:
        if arguments.set_since:
            print(canonical(set_anchor(store, arguments.set_since)))
            return 0
        from okx import OKX
        report = check(store, OKX(config), config, arguments.window_days, arguments.tolerance, arguments.since)
    finally:
        store.close()
    print(json.dumps(report, ensure_ascii=False, indent=2) if arguments.json else canonical(report))
    return 0 if report["severity"] == "ok" else (2 if report["severity"] == "unknown" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
