"""Direction-aware, cost-adjusted risk checks and OKX contract sizing."""
import math
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP

from common import derived_levels, timestamp
from market import quote, signal
from regime import gate_view
from schema import PROPOSAL, calculate_rr, validate


def dec(value):
    return Decimal(str(value))


def floor_lot(value, lot):
    return (dec(value)/dec(lot)).to_integral_value(rounding=ROUND_DOWN)*dec(lot)


def estimated_cost_fraction(config):
    """Expected round-trip cost as a fraction of entry notional.

    Calibrated against settled records (2026-09-15): real taker fees are 0.05% per
    side, real funding over 0.3-48h holds averages 0.0073% of notional, and slippage
    is estimated at half the maximum permitted spread because `max_spread_pct`
    already bounds the book we may enter at.

    This must NOT reuse `slippage_pct`. That key is the IOC limit band - the worst
    price we permit ourselves - which is a guard, not an expectation. Charging the
    full band as expected cost inflated this figure ~3x and, because `calculate_rr`
    subtracts cost from the reward AND adds it to the risk, it vetoed live proposals
    as `rr_too_low`: a trade with a 1% stop and a 2.5% target scores 1.65 under the
    old figure and 2.18 under this one.
    """
    return (2 * config["taker_fee_pct"] + config["expected_slippage_pct"]
            + config["expected_funding_pct"])


def estimated_trade_cost(entry_notional, exit_notional, config):
    """Expected cost of a round trip, in quote currency.

    Shares `estimated_cost_fraction` with the gates so a simulation cannot be priced
    against a different cost model than the one that decides live entries.
    """
    return ((entry_notional + exit_notional) * config["taker_fee_pct"]
            + entry_notional * (config["expected_slippage_pct"]
                                + config["expected_funding_pct"]))


def instrument_valid(instrument, config):
    return (instrument["instId"] in config["symbols"] and instrument.get("state") == "live"
            and instrument.get("ctType") == "linear" and instrument.get("settleCcy") == "USDT"
            and instrument.get("ctValCcy") == instrument["instId"].split("-")[0])


STRENGTHS = ("strong", "medium", "weak")

# The entry standard and the risk caps used to be literal dicts inside `evaluate()`,
# which meant the two things most likely to need to change over time - how far the
# target must sit, and how much risk each signal grade may take - were the only knobs
# a strategy advisor could not reach. They are configuration now, with the historical
# values as defaults so nothing moves until someone changes them deliberately.
DEFAULT_RR_MIN = {"strong": 2.0, "medium": 2.5, "weak": 3.0}
DEFAULT_RISK_CAP = {"strong": .005, "medium": .003, "weak": .0015}


def _strength_value(config, prefix, strength):
    """Read `<prefix>_<strength>`, falling back to the historical default.

    A flat key per grade (rather than a nested dict) so the advisor's `TUNABLE`
    whitelist and the config validator can both reason about it as an ordinary number.
    """
    defaults = DEFAULT_RR_MIN if prefix == "rr_min" else DEFAULT_RISK_CAP
    value = (config or {}).get("%s_%s" % (prefix, strength))
    if value is None:
        return defaults[strength]
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError("invalid %s_%s" % (prefix, strength))


def rr_threshold(config, strength):
    """The configured minimum net R:R for one signal grade.

    Public so the offline rig reads the SAME entry standard the live gate enforces.
    A rig holding its own copy of the threshold is a rig that can silently drift from
    the gate it exists to predict - and it did: the rig never consulted this number at
    all, so a candidate that lowered `rr_min_medium` produced evidence byte-identical
    to the incumbent's and its score could never differ.
    """
    return _strength_value(config, "rr_min", strength)


def evaluate(proposal, current_price=None, config=None, snapshot=None, regime=None, now=None):
    errors = []
    now = time.time() if now is None else now
    # The regime gate only scales risk and removes entry templates; it can never
    # raise a limit above the configured ceiling (issue #15).
    view = gate_view(regime, now)
    config = config or {"symbols": [proposal.get("symbol")], "max_leverage": 3, "max_risk_pct": .005,
                        "taker_fee_pct": .0005, "expected_slippage_pct": .0005,
                        "expected_funding_pct": .0003,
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
    risk_limit = (min(config["max_risk_pct"], _strength_value(config, "risk_cap", proposal["signal_strength"]))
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
    # Friction is a fraction of R, not of notional: position size follows a fixed risk
    # budget, so a stop close to entry buys a LARGER position and pays proportionally
    # more of R in costs - friction_R = cost_fraction / stop_distance_pct. Measured on
    # settled trades, a 0.412% stop paid 0.243R while a 1.705% stop paid 0.071R, so a
    # tight stop is a friction multiplier rather than a risk reducer. The floor is
    # derived from the configured cost model, not hard-coded, so recalibrating costs
    # moves it automatically.
    friction_budget = config.get("max_friction_r", 0.10)
    if friction_budget > 0 and entry > 0 and abs(entry - sl) / entry < cost / friction_budget:
        errors.append("sl_too_tight")
    # Current price is only a freshness check; R:R uses the immutable proposal entry.
    rr = calculate_rr(proposal, None, cost)
    if rr < rr_threshold(config, proposal["signal_strength"]):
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
        # Route B: the exit geometry is POLICY, not the proposer's choice. The executor
        # places `proposal["stop_loss"]/["tp1"]/["tp2"]` verbatim, so whatever the
        # proposer writes IS the traded geometry - and it had drifted far from policy
        # (settled trades ran tp1_r 2.70-6.52 against a 2.5 default), which made every
        # geometry knob in the policy unreachable in live trading. The levels must now be
        # the ones `common.derived_levels` produces; a free-hand target is refused here
        # instead of being traded. Tolerance is 2% of R, which absorbs rounding to
        # tickSz without admitting a substituted geometry.
        derived = derived_levels(entry, f["atr"], proposal["direction"], config)
        tolerance = 0.02 * derived["risk"]
        if (abs(sl - derived["stop_loss"]) > tolerance
                or abs(tp1 - derived["tp1"]) > tolerance
                or abs(tp2 - derived["tp2"]) > tolerance):
            errors.append("geometry_off_policy")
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
                     + entry*dec(estimated_cost_fraction(config)))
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
