#!/usr/bin/env python3
"""Compare the modelled cost of trading against what the exchange actually charged.

The cost model decides real verdicts: `calculate_rr` subtracts cost from the reward
and adds it to the risk, so the fraction it charges moves the entry boundary and can
veto a proposal outright as `rr_too_low`. It therefore cannot be an assumption that
is never revisited - this report is the feedback path that keeps it calibrated.

Three questions, in order of how much they matter:

1. **Realized cost vs modelled.** Fees and funding come from settled records, so this
   is measurement, not estimate. If the model overcharges, it is rejecting trades that
   would have paid for themselves; if it undercharges, risk is understated.
2. **Realized slippage.** Entry quotes are recorded at decision time
   (`execution.entry_quote`), so slippage = fill - mid is measurable per trade.
   Records written before that instrumentation existed can still be judged against the
   band: `plan.limit_price` is the worst price we permitted, so a fill better than it
   confirms the limit did its job.
3. **Cost in R.** The comparable figure across instruments, since position size varies
   with the stop distance: `cost/R = round_trip_fraction / stop_distance_pct`.

Read-only; safe to run any time.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Store, load_config, timestamp
from risk_gate import estimated_cost_fraction


def notional_of(execution, settlement):
    """Quote-currency notional. The contract value is NOT 1: BTC contracts are 0.01 BTC."""
    entry = float(settlement.get("avg_entry_price") or execution.get("entry_price") or 0)
    qty = float(settlement.get("entry_qty") or execution.get("plan", {}).get("quantity") or 0)
    ct_val = float(settlement.get("ct_val") or execution.get("plan", {}).get("contract_value") or 1)
    return entry * qty * ct_val, entry, qty, ct_val


def rows_for(store):
    rows = []
    for execution in store.all("execution"):
        if execution.get("state") != "closed":
            continue
        settlement = execution.get("settlement") or {}
        notional, entry, qty, ct_val = notional_of(execution, settlement)
        if notional <= 0:
            continue
        stop = execution.get("plan", {}).get("stop_price")
        risk = abs(entry - float(stop)) * ct_val * qty if stop else 0.0
        fees = abs(float(settlement.get("fees") or 0))
        funding = abs(float(settlement.get("funding") or 0))
        quote = execution.get("entry_quote") or {}
        mid = None
        if quote.get("bid") and quote.get("ask"):
            mid = (float(quote["bid"]) + float(quote["ask"])) / 2
        slip = None
        if mid:
            slip = (entry - mid) / mid
        limit = execution.get("plan", {}).get("limit_price")
        rows.append({"symbol": execution["proposal"]["symbol"],
                     "direction": execution["proposal"]["direction"],
                     "notional": notional, "risk": risk, "fees": fees, "funding": funding,
                     "cost": fees + funding,
                     "cost_fraction": (fees + funding) / notional,
                     "cost_r": ((fees + funding) / risk) if risk else None,
                     "stop_pct": abs(entry - float(stop)) / entry if stop else None,
                     "slippage": slip, "limit": limit, "entry": entry,
                     "modelled": execution.get("entry_cost_fraction")})
    return rows


def main():
    store = Store()
    try:
        config = load_config()
        rows = rows_for(store)
    finally:
        store.close()
    modelled = estimated_cost_fraction(config)

    print("cost model in force: strategy_version=%s" % config["strategy_version"])
    print("   charged   %.4f%% of notional  (2 x taker + expected slippage + expected funding)"
          % (100 * modelled))
    print("   guard     %.4f%% is slippage_pct, the IOC band - a bound, not an expectation\n"
          % (100 * config["slippage_pct"]))

    if not rows:
        print("no settled executions yet; nothing to compare.")
        return

    print("%-16s %-5s %10s %8s %8s %9s %9s  %s"
          % ("symbol", "dir", "notional", "cost%", "cost/R", "stop%", "slip%", "entry quote?"))
    for row in rows:
        print("%-16s %-5s %10.3f %7.4f%% %8s %8s %9s  %s"
              % (row["symbol"], row["direction"], row["notional"], 100 * row["cost_fraction"],
                 ("%+.3f" % row["cost_r"]) if row["cost_r"] is not None else "-",
                 ("%.3f" % (100 * row["stop_pct"])) if row["stop_pct"] else "-",
                 ("%+.4f" % (100 * row["slippage"])) if row["slippage"] is not None else "n/a",
                 "yes" if row["modelled"] is not None else "no (pre-instrumentation)"))

    measured = [row["cost_fraction"] for row in rows if row["fees"] > 0]
    incomplete = len(rows) - len(measured)
    if measured:
        mean_realized = sum(measured) / len(measured)
        print("\nrealized cost: mean %.4f%% of notional over %d settled trade(s)%s"
              % (100 * mean_realized, len(measured),
                 " (%d record(s) excluded: no fee data settled)" % incomplete if incomplete else ""))
        print("modelled     :      %.4f%%" % (100 * modelled))
        ratio = modelled / mean_realized if mean_realized else 0
        print("model/real   : %.2fx  %s" % (ratio,
              "overcharging" if ratio > 1.05 else
              "undercharging" if ratio < 0.95 else "calibrated"))
        print("   (the model deliberately exceeds measured fees and funding, because it also")
        print("    charges an estimated slippage that these records cannot yet confirm)")

    # Cost in R is driven by the stop distance, since size follows the stop: a tight
    # stop buys a bigger position for the same risk budget, and cost scales with notional.
    sample = [row for row in rows if row["cost_r"] is not None and row["stop_pct"]]
    if sample:
        widest = max(sample, key=lambda r: r["stop_pct"])
        tightest = min(sample, key=lambda r: r["stop_pct"])
        print("\ncost/R tracks stop distance (cost%% / stop%%):")
        print("   widest  stop %.3f%% -> cost %+.3fR  (%s)"
              % (100 * widest["stop_pct"], widest["cost_r"], widest["symbol"]))
        print("   tightest stop %.3f%% -> cost %+.3fR  (%s)"
              % (100 * tightest["stop_pct"], tightest["cost_r"], tightest["symbol"]))
        print("   => to hold friction under 0.10R the stop must sit >= %.2f%% from entry"
              % (100 * modelled / 0.10))

    missing = [row for row in rows if row["modelled"] is None]
    if missing:
        print("\n%d record(s) predate entry-quote instrumentation: slippage is only"
              % len(missing))
        print("partially measurable for them via plan.limit_price vs the fill.")


if __name__ == "__main__":
    main()
