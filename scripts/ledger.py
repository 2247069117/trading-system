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

Two alignments learned from the 2026-09-13 false alarm, both about the two sides
being cut by different clocks (`ts` for bills, `closed_at` for local trades):
  * a rolling cut inside the book drops the entry fee and early funding of a trade
    the local side still counts in full, so the stored anchor (where the book
    begins) wins over the rolling window;
  * an execution still open has already been billed by the exchange but is not
    booked locally until it settles, so its own bills are taken off both sides
    until the settlement lands.

`--set-since` pins the comparison start in the store (not in config, whose digest is
`policy_hash`), so a locally booked history that legitimately lacks older trades is
not reported as drift forever. With the anchor winning over the rolling window the
comparison reaches past the live bills endpoint's ~7-day retention, so the reader
continues into `/account/bills-archive`; a window that outgrows the page budget
still reports `unknown` rather than a guess.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

from alert import emit
from common import Store, canonical, load_config, utcnow

PAGE_LIMIT = 100
PAGE_CAP = 20  # bills pages per check: far past the 7-day floor, still bounded
DEFAULT_WINDOW_DAYS = 7
DEFAULT_TOLERANCE = 0.01
ENTRY_SLACK_MS = 60_000  # an entry bill lands at the fill, a moment after entry_at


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
    """Compared window start: the book's anchor, or the rolling window without one.

    The anchor wins over the rolling window on purpose: both sides of the check are
    cut by different clocks (bills by their own `ts`, local trades by `closed_at`),
    so a rolling cut inside the book drops the entry fee and early funding of a trade
    the local side still counts in full and the difference reads as drift. That is
    exactly what happened on 2026-09-13, one week after the anchor was pinned: the
    7-day window slid past it and 0.0101 USDT of already-booked bills fell out. The
    rolling window applies where no anchor pins the book's start.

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
    return anchor if anchor else rolling


def set_anchor(store, since):
    """Pin the comparison start, so a book that never held older trades is not drift."""
    store.put("ledger", "since", {"since": since, "at": utcnow()})
    return store.get("ledger", "since") or {}


def _oldest_identifier(rows):
    """The lowest billId in a batch: the cursor for paging further into the past."""
    identifiers = [str(row["billId"]) for row in rows if row.get("billId")]
    return min(identifiers, key=int) if identifiers else None


def bills_covering(exchange, since_ms, page_limit=PAGE_LIMIT, max_pages=PAGE_CAP):
    """Bills back to the window start, paging the live endpoint then the archive.

    `/account/bills` keeps only about a week, so a window that reaches past it must
    continue in `/account/bills-archive` — reading one source and treating its empty
    page as the end of history silently drops the oldest rows of the window, which
    then read as drift. Both endpoints page by `billId` in the same id space, so the
    collection continues from the oldest id already read and never re-reads a bill.

    Cursors walk into the past, so covering the window means reaching a `ts` at or
    before `since_ms`. Exhausting the page budget first is `truncated`, which the
    caller reports as `unknown` — a window that was not fully read is not healthy.
    """
    rows, cursor = [], None
    for source, is_last in ((exchange.bills, False), (exchange.bills_archive, True)):
        pages = 0
        while pages < max_pages:
            pages += 1
            batch = source(None, limit=page_limit, after=cursor)
            if not batch:
                if is_last:
                    return {"rows": rows, "truncated": False}  # no older history exists
                cursor = _oldest_identifier(rows)
                if cursor is None and rows:
                    return {"rows": rows, "truncated": True}  # cannot page deeper safely
                break
            rows.extend(batch)
            if min(int(row.get("ts") or 0) for row in batch) <= since_ms:
                return {"rows": rows, "truncated": False}
            following = _oldest_identifier(batch)
            if not following or following == cursor:
                return {"rows": rows, "truncated": True}
            cursor = following
            time.sleep(0.12)
        else:
            return {"rows": rows, "truncated": True}  # page budget spent, window not reached
    return {"rows": rows, "truncated": True}


def exchange_totals(exchange, since_ms, page_limit=PAGE_LIMIT, max_pages=PAGE_CAP, rows=None, truncated=False):
    """Trade PnL, fees and funding the exchange's own bills report in the window.

    `rows` lets the caller read the bills once and reuse them for the unsettled
    attribution; passing none reads them here, with the same page budget.
    """
    if rows is None:
        page = bills_covering(exchange, since_ms, page_limit, max_pages)
        rows, truncated = page["rows"], page["truncated"]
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


def unsettled_totals(store, since_ms, rows, active=None):
    """Exchange flows of executions the local book has not settled yet.

    A trade enters the book only when its execution closes, while the exchange bills
    its fills the moment they happen: an open position's entry fee, funding and any
    partial-close PnL sit on the exchange side alone and read as drift. Attribute
    those bills to the executions that are still open and take them off both sides,
    so a live position does not look like a bookkeeping error.

    The caller reads the bills once and hands them to both sides of the check.
    """
    if active is None:
        active = [e for e in store.all("execution") if e.get("state") == "active"]
    if not active:
        return {"executions": 0, "total": 0.0}
    total = 0.0
    claimed = set()
    for execution in active:
        symbol = (execution.get("proposal") or {}).get("symbol")
        opened = execution.get("entry_at") or execution.get("created_at")
        if not symbol or not opened:
            continue
        started_ms = max(since_ms, int(float(opened) * 1000) - ENTRY_SLACK_MS)
        for index, row in enumerate(rows):
            if index in claimed or int(row.get("ts") or 0) < started_ms:
                continue
            if row.get("instId") != symbol:
                continue
            claimed.add(index)
            kind = str(row.get("type"))
            if kind == "2":
                total += _amount(row.get("pnl")) + _amount(row.get("fee")) + _amount(row.get("fundingFee"))
            elif kind == "8":
                total += _amount(row.get("pnl")) or _amount(row.get("balChg"))
    return {"executions": len(active), "total": total}


def check(store, exchange, config, window_days=None, tolerance=None, since=None, now_ms=None,
          page_limit=PAGE_LIMIT, max_pages=PAGE_CAP):
    tolerance = float(tolerance if tolerance is not None else config.get("ledger_drift_tolerance", DEFAULT_TOLERANCE))
    since_ms = window_start(store, now_ms=now_ms, window_days=window_days, since=since)
    page = bills_covering(exchange, since_ms, page_limit, max_pages)
    exchange_side = exchange_totals(exchange, since_ms, page_limit, max_pages,
                                    rows=page["rows"], truncated=page["truncated"])
    unsettled = unsettled_totals(store, since_ms, page["rows"])
    local_side = local_totals(store, since_ms)
    settled_exchange = exchange_side["total"] - unsettled["total"]
    drift = settled_exchange - local_side["total"]
    report = {"schema_version": 2, "checked_at": utcnow(), "since_ms": since_ms,
              "since": datetime.fromtimestamp(since_ms / 1000, tz=timezone.utc).isoformat(),
              "tolerance": tolerance, "exchange": exchange_side, "unsettled": unsettled,
              "settled_exchange": settled_exchange, "local": local_side,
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
             {"drift": drift, "tolerance": tolerance, "exchange": exchange_side,
              "unsettled": unsettled, "local": local_side})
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
