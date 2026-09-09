#!/usr/bin/env python3
"""Deterministic market-regime gate (issue #15, form A).

Translates observable market state into a bounded risk multiplier and a set of
disabled entry templates. This is a pure script: no model, no token spend and no
exchange writes. It never replaces the A/B/C templates; it only decides how much
risk they may take and which of them is allowed to fire in the current regime.

Policy lives in the tracked `state/regime.json` file so the thresholds can be
reviewed and diffed without changing `state/config.json` (which is part of the
registered strategy policy hash).
"""
import math
import time
from pathlib import Path

from common import ROOT, read_json, timestamp, utcnow
from market import atr_series, candles_sorted

SCHEMA_VERSION = 1
LABELS = ("trending", "choppy", "high_volatility")
# Higher severity wins when reference symbols disagree: the defensive label is used.
SEVERITY = {"trending": 0, "choppy": 1, "high_volatility": 2}
DEFAULT_POLICY = {
    "enabled": True,
    "reference_symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
    "atr_rank_high": 0.90,
    "atr_window_hours": 336,
    "funding_extreme_pct": 0.001,
    "trend_slope_pct": 0.02,
    "trend_lookback_hours": 24,
    "ttl_seconds": 3600,
    "risk_multiplier": {"high_volatility": 0.5, "choppy": 0.75, "trending": 1.0},
    "disabled_conditions": {"high_volatility": [], "choppy": ["B"], "trending": []},
}
NEUTRAL = {"label": "neutral", "risk_multiplier": 1.0, "disabled_conditions": [], "fresh": False}


def _fraction(policy, key):
    value = policy.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < float(value) <= 1:
        raise ValueError("regime." + key + " must be a fraction in (0,1]")
    return float(value)


def _validate(policy):
    if not isinstance(policy.get("enabled"), bool):
        raise ValueError("regime.enabled must be a boolean")
    symbols = policy.get("reference_symbols")
    if not isinstance(symbols, list) or not symbols or any(not isinstance(s, str) or not s for s in symbols):
        raise ValueError("regime.reference_symbols must be a non-empty list of symbols")
    for key in ("atr_rank_high", "funding_extreme_pct", "trend_slope_pct"):
        _fraction(policy, key)
    for key, upper in (("atr_window_hours", 720), ("trend_lookback_hours", 168), ("ttl_seconds", 86400)):
        value = policy.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
            raise ValueError("regime." + key + " must be an integer between 1 and " + str(upper))
    if int(policy["trend_lookback_hours"]) >= int(policy["atr_window_hours"]):
        raise ValueError("regime.trend_lookback_hours must be below regime.atr_window_hours")
    multipliers, disabled = policy.get("risk_multiplier"), policy.get("disabled_conditions")
    if not isinstance(multipliers, dict) or not isinstance(disabled, dict):
        raise ValueError("regime.risk_multiplier and regime.disabled_conditions must be objects")
    for label in LABELS:
        value = multipliers.get(label)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < float(value) <= 1:
            raise ValueError("regime.risk_multiplier." + label + " must be in (0,1]")
        conditions = disabled.get(label, [])
        if not isinstance(conditions, list) or any(c not in ("A", "B", "C") for c in conditions):
            raise ValueError("regime.disabled_conditions." + label + " must be a subset of A/B/C")
    return policy


def policy(config=None, root=ROOT):
    """Merge built-in defaults, the tracked regime file and any config override."""
    value = {"enabled": DEFAULT_POLICY["enabled"],
             "reference_symbols": list(DEFAULT_POLICY["reference_symbols"]),
             "atr_rank_high": DEFAULT_POLICY["atr_rank_high"],
             "atr_window_hours": DEFAULT_POLICY["atr_window_hours"],
             "funding_extreme_pct": DEFAULT_POLICY["funding_extreme_pct"],
             "trend_slope_pct": DEFAULT_POLICY["trend_slope_pct"],
             "trend_lookback_hours": DEFAULT_POLICY["trend_lookback_hours"],
             "ttl_seconds": DEFAULT_POLICY["ttl_seconds"],
             "risk_multiplier": dict(DEFAULT_POLICY["risk_multiplier"]),
             "disabled_conditions": {k: list(v) for k, v in DEFAULT_POLICY["disabled_conditions"].items()}}
    path = Path(root) / "state" / "regime.json"
    if path.exists():
        override = read_json(path)
        if not isinstance(override, dict):
            raise ValueError("state/regime.json must contain a JSON object")
        value.update(override)
    override = (config or {}).get("regime")
    if isinstance(override, dict):
        value.update(override)
    return _validate(value)


def classify(candles, funding, current_policy, now=None):
    """Label one symbol from confirmed 1h candles and the current funding rate."""
    rows = candles_sorted(candles, 3600, now)
    atrs = atr_series(rows)
    window = atrs[-int(current_policy["atr_window_hours"]):]
    current = atrs[-1]
    rank = sum(1 for value in window if value <= current) / len(window)
    lookback = int(current_policy["trend_lookback_hours"])
    closes = [float(row[4]) for row in rows]
    if len(closes) <= lookback:
        raise ValueError("insufficient trend history")
    slope = (closes[-1] - closes[-1-lookback]) / closes[-1-lookback]
    rate = float(funding)
    if not all(math.isfinite(value) for value in (current, rank, slope, rate)):
        raise ValueError("non-finite regime metric")
    if rank >= float(current_policy["atr_rank_high"]) or abs(rate) >= float(current_policy["funding_extreme_pct"]):
        label = "high_volatility"
    elif abs(slope) >= float(current_policy["trend_slope_pct"]):
        label = "trending"
    else:
        label = "choppy"
    return {"label": label, "atr": current, "atr_rank": rank,
            "atr_window_p95": sorted(window)[max(0, math.ceil(len(window)*0.95)-1)],
            "funding": rate, "trend_slope_pct": slope, "price": closes[-1],
            "bars": len(rows)}


def assess(exchange, config=None, now=None, root=ROOT):
    """Read reference symbols and return a sealed regime record.

    A data failure is recorded and the gate stays neutral (multiplier 1.0, no
    disabled template). Availability failures must not become a trading halt:
    issue #14 is exactly about false fail-closed halts.
    """
    current_policy = policy(config, root)
    now = time.time() if now is None else now
    created = utcnow()
    if not current_policy["enabled"]:
        return {"schema_version": SCHEMA_VERSION, "created_at": created, "state": "disabled",
                "label": "neutral", "risk_multiplier": 1.0, "disabled_conditions": [],
                "metrics": {}, "errors": [], "policy": current_policy}
    metrics, errors = {}, []
    for symbol in current_policy["reference_symbols"]:
        try:
            rows = exchange.candles(symbol, "1H", 735)
            funding = float(exchange.funding(symbol)["fundingRate"])
            metrics[symbol] = classify(rows, funding, current_policy, now)
        except Exception as exc:
            errors.append({"symbol": symbol, "error": str(exc).splitlines()[0][:300]})
    labels = [value["label"] for value in metrics.values()]
    if not labels:
        return {"schema_version": SCHEMA_VERSION, "created_at": created, "state": "unavailable",
                "label": "unknown", "risk_multiplier": 1.0, "disabled_conditions": [],
                "metrics": {}, "errors": errors, "policy": current_policy}
    label = max(labels, key=lambda item: SEVERITY[item])
    return {"schema_version": SCHEMA_VERSION, "created_at": created, "state": "assessed",
            "label": label, "risk_multiplier": float(current_policy["risk_multiplier"][label]),
            "disabled_conditions": sorted(set(current_policy["disabled_conditions"].get(label, []))),
            "metrics": metrics, "errors": errors, "policy": current_policy}


def gate_view(record, now=None):
    """Normalize a stored regime record for the deterministic risk gate.

    The applied policy is read from the record itself, so a decision is auditable
    against the exact thresholds in force when the regime was assessed.
    """
    now = time.time() if now is None else now
    if not record:
        return {**NEUTRAL, "state": "missing"}
    if record.get("state") != "assessed":
        return {**NEUTRAL, "state": str(record.get("state", "invalid"))}
    applied = record.get("policy") or DEFAULT_POLICY
    if not applied.get("enabled", True):
        return {**NEUTRAL, "state": "disabled"}
    try:
        age = now - timestamp(record["created_at"])
    except (KeyError, TypeError, ValueError):
        return {**NEUTRAL, "state": "invalid"}
    if age < -5 or age > float(applied.get("ttl_seconds", DEFAULT_POLICY["ttl_seconds"])):
        return {**NEUTRAL, "state": "stale", "label": record.get("label")}
    return {"label": record.get("label"), "risk_multiplier": float(record.get("risk_multiplier", 1.0)),
            "disabled_conditions": list(record.get("disabled_conditions") or []),
            "fresh": True, "state": "assessed", "assessed_at": record.get("created_at")}


if __name__ == "__main__":
    import argparse

    from common import canonical, load_config, save_json
    from okx import OKX

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(Path(ROOT) / "state" / "analytics" / "regime-latest.json"))
    args = parser.parse_args()
    config = load_config()
    value = assess(OKX(config), config)
    save_json(Path(args.output), value)
    print(canonical(value))
