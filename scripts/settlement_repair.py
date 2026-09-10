#!/usr/bin/env python3
"""Repair trade results settled before the contract-value and funding fixes.

Two defects are corrected here, both discovered by reconciling the local book
against the exchange's own bills (issues #23 and #25):

  * `ctVal * ctMult` was missing from settlement, so the PnL of a price move was
    recorded without the contract-value factor: BTC-USDT-SWAP losses were inflated
    100x, XRP-USDT-SWAP losses shrank 100x, and only instruments whose ctVal is 1
    (for example SOL-USDT-SWAP) were exact. `gross_pnl` was linear in that factor,
    so re-applying it recovers the true figure exactly without the fills, which
    expire from the API after a few days.
  * funding was summed from "the newest bills for the symbol" instead of the
    position's own lifetime, so a closed position's funding was charged to a later
    trade on the same instrument.

Dry run by default; writing requires both `--apply` and
`TRADING_SETTLEMENT_REPAIR=YES`. Original values are preserved under `correction`
so the repair stays auditable, and the execution's settlement copy is updated
together with the ledger record.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from common import Store, canonical, load_config, utcnow
from ledger import epoch_ms
from okx import OKX

REASON = ("signed contract-value scaling missing from settlement: the price "
          "difference was recorded as a quote-currency amount without ctVal")

FUNDING_REASON = ("funding was taken from the newest bills for the symbol instead of "
                  "the position's own lifetime, charging an unrelated position's funding")

CORRECTED_KEYS = ("schema_version", "qty_unit", "ct_val", "ct_val_assumed",
                  "gross_pnl", "funding", "net_pnl", "net_pnl_pct", "correction")


def contract_values(exchange):
    """ctVal * ctMult per instrument, read from the exchange rather than assumed."""
    values = {}
    for instrument in exchange.instruments():
        value = (float(instrument.get("ctVal") or 0)
                 * float(instrument.get("ctMult") or 1))
        if value > 0:
            values[instrument["instId"]] = value
    return values


def funding_within(exchange, symbol, entry_ms, close_ms):
    """Funding the exchange charged while the position was open, from its own bills."""
    total = 0.0
    for bill in exchange.bills(symbol):
        if str(bill.get("type")) != "8":
            continue
        stamp = int(bill.get("ts") or 0)
        if entry_ms - 1000 <= stamp <= close_ms:
            total += float(bill.get("pnl") or bill.get("balChg") or 0)
    return total


def corrected_record(result, ct_val, equity, now, funding=None) -> dict | None:
    """The repaired ledger entry, or None when the record needs no correction."""
    if result.get("estimated"):
        return None
    scaled = int(result.get("schema_version") or 0) >= 3
    if (scaled or result.get("correction")) and funding is None:
        return None
    gross = float(result.get("gross_pnl") or 0)
    scaled_gross = gross if scaled else gross * ct_val
    fees = float(result.get("fees") or 0)
    stored_funding = float(result.get("funding") or 0)
    repaired_funding = stored_funding if funding is None else float(funding)
    net = scaled_gross + fees + repaired_funding
    correction = dict(result.get("correction") or {})
    if not scaled:
        correction.update({"reason": REASON, "tool": "settlement_repair.py",
                           "applied_at": now, "scaled_by": ct_val,
                           "original_gross_pnl": gross,
                           "original_net_pnl": result.get("net_pnl"),
                           "original_net_pnl_pct": result.get("net_pnl_pct")})
    record = dict(result)
    record.update({"schema_version": 3, "qty_unit": "contract", "ct_val": ct_val,
                   "ct_val_assumed": False, "gross_pnl": scaled_gross,
                   "net_pnl": net,
                   "net_pnl_pct": (net / equity) if equity else result.get("net_pnl_pct"),
                   "correction": correction})
    if funding is not None and abs(repaired_funding - stored_funding) > 1e-12:
        record["funding"] = repaired_funding
        correction["funding"] = {"reason": FUNDING_REASON, "applied_at": now,
                                 "before": stored_funding, "after": repaired_funding}
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="write corrections (also needs TRADING_SETTLEMENT_REPAIR=YES)")
    parser.add_argument("--json", action="store_true", help="indented JSON output")
    args = parser.parse_args()
    if args.apply and os.environ.get("TRADING_SETTLEMENT_REPAIR") != "YES":
        raise SystemExit("refused: set TRADING_SETTLEMENT_REPAIR=YES to write corrections")
    config = load_config()
    store = Store()
    try:
        exchange = OKX(config)
        values = contract_values(exchange)
        executions = {item["id"]: item for item in store.all("execution")}
        changes = []
        for result in store.all("trade_result"):
            proposal_id = result.get("proposal_id")
            ct_val = values.get(result.get("symbol"))
            if not ct_val:
                changes.append({"proposal_id": proposal_id, "status": "skipped",
                                "reason": f"no contract value for {result.get('symbol')}"})
                continue
            execution = executions.get(result.get("execution_id")) or {}
            equity = float(execution.get("account_equity") or 0)
            funding = None
            if execution.get("entry_at"):
                entry_ms = int(float(execution["entry_at"]) * 1000)
                close_ms = epoch_ms(result.get("closed_at")) or int(time.time() * 1000)
                funding = funding_within(exchange, result.get("symbol"), entry_ms, close_ms)
            record = corrected_record(result, ct_val, equity, utcnow(), funding)
            if record is None:
                changes.append({"proposal_id": proposal_id, "status": "skipped",
                                "reason": "already corrected or equity-delta estimate"})
                continue
            changes.append({"proposal_id": proposal_id,
                            "status": "corrected" if args.apply else "would correct",
                            "symbol": record["symbol"], "ct_val": ct_val,
                            "gross_pnl": {"before": result.get("gross_pnl"), "after": record["gross_pnl"]},
                            "funding": {"before": result.get("funding"), "after": record["funding"]},
                            "net_pnl": {"before": result.get("net_pnl"), "after": record["net_pnl"]}})
            if not args.apply:
                continue
            store.put("trade_result", proposal_id, record)
            if execution:
                settlement = dict(execution.get("settlement") or {})
                settlement.update({key: record[key] for key in CORRECTED_KEYS if key in record})
                execution["settlement"] = settlement
                store.put("execution", execution["id"], execution)
        output = {"applied": bool(args.apply), "count": len(changes), "records": changes}
        print(json.dumps(output, ensure_ascii=False, indent=2) if args.json else canonical(output))
        if not args.apply:
            print("# dry run: re-run with --apply and TRADING_SETTLEMENT_REPAIR=YES",
                  file=sys.stderr)
    finally:
        store.close()


if __name__ == "__main__":
    main()
