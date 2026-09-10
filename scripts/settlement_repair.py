#!/usr/bin/env python3
"""Repair trade results settled before the contract-value fix (issue #23).

Results written by the old settlement path treated the exchange's contract
quantity as base units, so the PnL of a price move was reported without the
`ctVal * ctMult` factor: BTC-USDT-SWAP losses were inflated 100x, XRP-USDT-SWAP
losses shrank 100x, and only instruments whose ctVal happens to be 1 (for example
SOL-USDT-SWAP) were exact. The signed scaling factor can be re-applied to a stored
record exactly, because `gross_pnl` was linear in it, so no exchange fills are
needed to recover the true figure (fills expire from the API after a few days).

Dry run by default; writing requires both `--apply` and
`TRADING_SETTLEMENT_REPAIR=YES`. The original values are preserved under
`correction` so the repair stays auditable, and the execution's settlement copy is
updated together with the ledger record.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from common import Store, canonical, load_config, utcnow
from okx import OKX

REASON = ("signed contract-value scaling missing from settlement: the price "
          "difference was recorded as a quote-currency amount without ctVal")

CORRECTED_KEYS = ("schema_version", "qty_unit", "ct_val", "ct_val_assumed",
                  "gross_pnl", "net_pnl", "net_pnl_pct", "correction")


def contract_values(exchange):
    """ctVal * ctMult per instrument, read from the exchange rather than assumed."""
    values = {}
    for instrument in exchange.instruments():
        value = (float(instrument.get("ctVal") or 0)
                 * float(instrument.get("ctMult") or 1))
        if value > 0:
            values[instrument["instId"]] = value
    return values


def corrected_record(result, ct_val, equity, now) -> dict | None:
    """The repaired ledger entry, or None when the record needs no correction."""
    if result.get("estimated") or result.get("correction"):
        return None
    if int(result.get("schema_version") or 0) >= 3:
        return None
    gross = float(result.get("gross_pnl") or 0)
    fees = float(result.get("fees") or 0)
    funding = float(result.get("funding") or 0)
    net = gross * ct_val + fees + funding
    record = dict(result)
    record.update({
        "schema_version": 3,
        "qty_unit": "contract",
        "ct_val": ct_val,
        "ct_val_assumed": False,
        "gross_pnl": gross * ct_val,
        "net_pnl": net,
        "net_pnl_pct": (net / equity) if equity else result.get("net_pnl_pct"),
        "correction": {
            "reason": REASON,
            "tool": "settlement_repair.py",
            "applied_at": now,
            "scaled_by": ct_val,
            "original_gross_pnl": gross,
            "original_net_pnl": result.get("net_pnl"),
            "original_net_pnl_pct": result.get("net_pnl_pct"),
        },
    })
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
        values = contract_values(OKX(config))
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
            record = corrected_record(result, ct_val, equity, utcnow())
            if record is None:
                changes.append({"proposal_id": proposal_id, "status": "skipped",
                                "reason": "already corrected or equity-delta estimate"})
                continue
            changes.append({"proposal_id": proposal_id, "status": "corrected" if args.apply else "would correct",
                            "symbol": record["symbol"], "ct_val": ct_val,
                            "gross_pnl": {"before": result.get("gross_pnl"), "after": record["gross_pnl"]},
                            "net_pnl": {"before": result.get("net_pnl"), "after": record["net_pnl"]}})
            if not args.apply:
                continue
            store.put("trade_result", proposal_id, record)
            if execution:
                settlement = dict(execution.get("settlement") or {})
                settlement.update({key: record[key] for key in CORRECTED_KEYS})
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
