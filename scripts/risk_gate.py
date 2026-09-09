"""Direction-aware, cost-adjusted risk checks and OKX contract sizing."""
import math
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from common import timestamp
from market import quote, signal
from regime import gate_view
from schema import PROPOSAL, calculate_rr, validate


def dec(value):
    return Decimal(str(value))


def floor_lot(value, lot):
    return (dec(value)/dec(lot)).to_integral_value(rounding=ROUND_DOWN)*dec(lot)


def estimated_cost_fraction(config, include_slippage=False):
    """Conservative round-trip cost fraction used by gates and simulations."""
    return (2 * config["taker_fee_pct"] + config["funding_reserve_pct"]
            + (config.get("slippage_pct", 0) if include_slippage else 0))


def estimated_trade_cost(entry_notional, exit_notional, config, include_slippage=True):
    reserve = config["funding_reserve_pct"]
    if include_slippage:
        reserve += config.get("slippage_pct", 0)
    return ((entry_notional + exit_notional) * config["taker_fee_pct"]
            + entry_notional * reserve)


def instrument_valid(instrument, config):
    return (instrument["instId"] in config["symbols"] and instrument.get("state") == "live"
            and instrument.get("ctType") == "linear" and instrument.get("settleCcy") == "USDT"
            and instrument.get("ctValCcy") == instrument["instId"].split("-")[0])


def evaluate(proposal, current_price=None, config=None, snapshot=None, now=None, regime=None):
    errors = []
    now = time.time() if now is None else now
    # The regime gate only scales risk and removes entry templates; it can never
    # raise a limit above the configured ceiling (issue #15).
    view = gate_view(regime, now)
    config = config or {"symbols": [proposal.get("symbol")], "max_leverage": 3, "max_risk_pct": .005,
                        "taker_fee_pct": .0006, "funding_reserve_pct": .002,
                        "allow_weak_signals": False, "proposal_ttl_seconds": 900, "snapshot_ttl_seconds": 300}
    try:
        validate(proposal, PROPOSAL)
        if not all(math.isfinite(proposal[k]) for k in ("entry_price", "stop_loss", "tp1", "tp2", "risk_pct")):
            raise ValueError("non-finite numeric input")
    except Exception as exc:
        return {"ok": False, "errors": ["invalid_schema: " + str(exc).splitlines()[0]], "calculated_rr": None}
    if proposal["symbol"] not in config["symbols"]:
        errors.append("symbol_not_allowed")
    if proposal["leverage"] > config["max_leverage"]:
        errors.append("leverage_exceeded")
    risk_limit = (min(config["max_risk_pct"], {"strong": .005, "medium": .003, "weak": .0015}[proposal["signal_strength"]])
                  * view["risk_multiplier"])
    if proposal["risk_pct"] > risk_limit:
        errors.append("risk_budget_exceeded")
    if proposal["condition"] in view["disabled_conditions"]:
        errors.append("condition_disabled_by_regime")
    age = now - timestamp(proposal["created_at"])
    if age < -5 or age >= config["proposal_ttl_seconds"]:
        errors.append("stale_or_future_proposal")
    long = proposal["direction"] == "long"
    sl, entry, tp1, tp2 = [proposal[k] for k in ("stop_loss", "entry_price", "tp1", "tp2")]
    if not (sl < entry < tp1 <= tp2 if long else sl > entry > tp1 >= tp2):
        errors.append("price_order_invalid")
    if current_price is not None and (not math.isfinite(current_price) or current_price <= 0 or abs(entry-current_price)/current_price >= config.get("max_entry_deviation_pct", .005)):
        errors.append("entry_too_far")
    if proposal["signal_strength"] == "weak" and not config["allow_weak_signals"]:
        errors.append("weak_signals_disabled")
    cost = estimated_cost_fraction(config)
    # Current price is only a freshness check; R:R uses the immutable proposal entry.
    rr = calculate_rr(proposal, None, cost)
    if rr < {"strong": 2, "medium": 2.5, "weak": 3}[proposal["signal_strength"]]:
        errors.append("rr_too_low")
    if snapshot is not None:
        if snapshot["symbol"] != proposal["symbol"]:
            errors.append("snapshot_symbol_mismatch")
        age = now - timestamp(snapshot["created_at"])
        if age < -5 or age >= config["snapshot_ttl_seconds"]:
            errors.append("stale_snapshot")
        f = snapshot["features"]
        if f["atr"] > f["atr_p95"]:
            errors.append("market_too_volatile")
        if abs(entry-sl) < f["atr"]:
            errors.append("sl_inside_atr")
        observed = signal(snapshot, proposal["direction"], proposal["condition"])["strength"]
        ranks = {"none": 0, "weak": 1, "medium": 2, "strong": 3}
        if ranks[observed] < ranks[proposal["signal_strength"]]:
            errors.append("signal_overstated")
        if snapshot["funding"] * (1 if long else -1) > .0001:
            errors.append("funding_extreme")
    return {"ok": not errors, "errors": errors, "calculated_rr": rr, "regime": view}


def size_order(proposal, ticker, instrument, account, config, regime=None):
    if not instrument_valid(instrument, config):
        raise ValueError("instrument is not a live allow-listed linear USDT swap")
    view = gate_view(regime)
    bid, ask, _ = quote(ticker, config)
    long = proposal["direction"] == "long"
    tick, lot = dec(instrument["tickSz"]), dec(instrument["lotSz"])
    contract = dec(instrument["ctVal"]) * dec(instrument.get("ctMult") or 1)
    if min(tick, lot, contract, dec(instrument["minSz"])) <= 0:
        raise ValueError("invalid contract metadata")
    # IOC limit bounds the worst entry price. Round towards the permitted price range.
    raw = dec(ask if long else bid) * (1 + dec(config["slippage_pct"])*(1 if long else -1))
    entry = (raw/tick).to_integral_value(rounding=ROUND_DOWN if long else ROUND_UP)*tick
    for key in ("stop_loss", "tp1", "tp2"):
        if dec(proposal[key]) % tick:
            raise ValueError("price is not a multiple of tickSz: " + key)
    gate = evaluate(proposal, float(entry), config, regime=regime)
    if not gate["ok"]:
        raise ValueError("entry recheck: " + ",".join(gate["errors"]))
    risk_per_coin = (abs(entry-dec(proposal["stop_loss"]))
                     + entry*dec(estimated_cost_fraction(config, include_slippage=True)))
    equity, available = dec(account["equity"]), dec(account["available"])
    if min(equity, available) <= 0:
        raise ValueError("no available equity")
    budget = equity*dec(proposal["risk_pct"])*dec(view["risk_multiplier"])
    contracts = min(budget/(risk_per_coin*contract),
                    equity*dec(config["max_notional_pct"])/(entry*contract),
                    equity*dec(config["max_margin_pct"])*dec(proposal["leverage"])/(entry*contract),
                    available*dec("0.90")*dec(proposal["leverage"])/(entry*contract))
    quantity = floor_lot(contracts, lot)
    if quantity < dec(instrument["minSz"]):
        raise ValueError("risk-sized quantity is below minSz")
    return {"quantity": str(quantity), "limit_price": str(entry), "stop_price": str(dec(proposal["stop_loss"])),
            "budget_usdt": float(budget), "estimated_max_loss_usdt": float(quantity*contract*risk_per_coin),
            "contract_value": str(contract), "lot": str(lot), "min_size": instrument["minSz"]}
