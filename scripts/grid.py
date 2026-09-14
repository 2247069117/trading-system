#!/usr/bin/env python3
"""Isolated OKX grid pilot (issue #18).

The grid runs on the exchange side through the OKX tradingBot grid API. This
module never places, cancels or resizes a v2 order and never writes v2 execution
state: it reads the v2 slot only to enforce mutual exclusion, and it keeps its
own records under the `grid` object kind.

Safety gates, all of which must pass before a real order is sent:
1. `state/grid.json` has `enabled: true`;
2. `TRADING_GRID_ENABLE_LIVE=YES` is set;
3. the CLI call passes `--confirm`;
4. the deterministic regime gate reports an `open_regimes` label;
5. no v2 execution is active and the v2 circuit breaker is clear;
6. the pilot capital is within the configured cap and the account can fund it.

A failed write with an unknown exchange result is never retried: the local
record is marked `unknown` and `sync` reconciles it by client ID.
"""
import argparse
import math
import os
import time
import uuid
from decimal import ROUND_DOWN, ROUND_UP
from pathlib import Path

from alert import emit
from common import ROOT, Store, canonical, digest, load_config, read_json, timestamp, utcnow
from market import quote
from okx import ExchangeError, OKX, UnknownResult
from regime import gate_view
from risk_gate import dec

LABELS = ("trending", "choppy", "high_volatility")
HARD_CAPITAL_CEILING = 100.0
# Local record states that claim the exchange still holds this pilot. `sync` and
# `stop` use them to converge a finished pilot; without that convergence a local
# record stays `running` forever and every consumer of the `grid` objects
# misreads a closed pilot as a live one.
GRID_LIVE_STATES = ("requested", "unknown", "running")
GRID_CLOSED_ABSENT = "absent_from_exchange"
DEFAULT_POLICY = {
    "enabled": False,
    "algo_ord_type": "grid",
    "symbol": "BTC-USDT",
    "pilot_capital_usdt": 25.0,
    "max_capital_usdt": 30.0,
    "grid_num": 20,
    "run_type": "1",
    "upper_pct": 0.08,
    "lower_pct": 0.08,
    "sl_buffer_pct": 0.02,
    "lever": 3,
    "open_regimes": ["choppy"],
    "close_regimes": ["trending", "high_volatility"],
    "require_v2_flat": True,
    "stop_type": "1",
    "max_spread_pct": 0.002,
    "min_equity_usdt": 50.0,
    # Advisory strategist overlay (issue #21). Off by default: when disabled a
    # stored suggestion has no effect at all.
    "strategist_enabled": False,
    "strategist_ttl_seconds": 3600,
}
# The strategist may only tune these four parameters; every gate stays with the
# operator policy and is never part of an overlay.
OVERLAY_FIELDS = ("upper_pct", "lower_pct", "grid_num", "pilot_capital_usdt")


def _number(value, key, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("grid." + key + " must be a finite number")
    if not low < float(value) <= high:
        raise ValueError("grid." + key + " must be within (" + str(low) + "," + str(high) + "]")
    return float(value)


def validate(value):
    if not isinstance(value.get("enabled"), bool):
        raise ValueError("grid.enabled must be a boolean")
    if value.get("algo_ord_type") not in ("grid", "contract_grid"):
        raise ValueError("grid.algo_ord_type must be grid or contract_grid")
    if not isinstance(value.get("symbol"), str) or not value["symbol"]:
        raise ValueError("grid.symbol is required")
    capital = _number(value.get("pilot_capital_usdt"), "pilot_capital_usdt", 0, HARD_CAPITAL_CEILING)
    cap = _number(value.get("max_capital_usdt"), "max_capital_usdt", 0, HARD_CAPITAL_CEILING)
    if capital > cap:
        raise ValueError("grid.pilot_capital_usdt exceeds grid.max_capital_usdt")
    grid_num = value.get("grid_num")
    if isinstance(grid_num, bool) or not isinstance(grid_num, int) or not 2 <= grid_num <= 170:
        raise ValueError("grid.grid_num must be an integer between 2 and 170")
    if value.get("run_type") not in ("1", "2"):
        raise ValueError("grid.run_type must be 1 (arithmetic) or 2 (geometric)")
    for key in ("upper_pct", "lower_pct", "sl_buffer_pct"):
        _number(value.get(key), key, 0, 0.5)
    _number(value.get("max_spread_pct"), "max_spread_pct", 0, 0.05)
    if isinstance(value.get("min_equity_usdt"), bool) or not isinstance(value.get("min_equity_usdt"), (int, float)):
        raise ValueError("grid.min_equity_usdt must be a number")
    if value["min_equity_usdt"] < 0:
        raise ValueError("grid.min_equity_usdt must not be negative")
    lever = value.get("lever")
    if isinstance(lever, bool) or not isinstance(lever, int) or not 1 <= lever <= 5:
        raise ValueError("grid.lever must be an integer between 1 and 5")
    if value.get("stop_type") not in ("1", "2"):
        raise ValueError("grid.stop_type must be 1 or 2")
    if not isinstance(value.get("require_v2_flat"), bool):
        raise ValueError("grid.require_v2_flat must be a boolean")
    if not isinstance(value.get("strategist_enabled"), bool):
        raise ValueError("grid.strategist_enabled must be a boolean")
    ttl = value.get("strategist_ttl_seconds")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 60 <= ttl <= 86400:
        raise ValueError("grid.strategist_ttl_seconds must be an integer between 60 and 86400")
    for key in ("open_regimes", "close_regimes"):
        labels = value.get(key)
        if not isinstance(labels, list) or any(label not in LABELS for label in labels):
            raise ValueError("grid." + key + " must be a subset of " + ", ".join(LABELS))
    if set(value["open_regimes"]) & set(value["close_regimes"]):
        raise ValueError("grid.open_regimes and grid.close_regimes must be disjoint")
    return value


def policy(root=ROOT):
    value = {**DEFAULT_POLICY, "open_regimes": list(DEFAULT_POLICY["open_regimes"]),
             "close_regimes": list(DEFAULT_POLICY["close_regimes"])}
    path = Path(root) / "state" / "grid.json"
    if path.exists():
        override = read_json(path)
        if not isinstance(override, dict):
            raise ValueError("state/grid.json must contain a JSON object")
        value.update(override)
    return validate(value)


def live_enabled():
    return os.environ.get("TRADING_GRID_ENABLE_LIVE") == "YES"


def overlay(store, value, now=None):
    """Return a fresh strategist overlay, or None when it must not apply."""
    if not value.get("strategist_enabled"):
        return None
    record = store.get("grid_overlay", "latest")
    if not record:
        return None
    if record.get("base_policy_hash") != digest(value):
        # The operator changed the policy after the suggestion: it is stale.
        return None
    now = time.time() if now is None else now
    try:
        if now > timestamp(record["expires_at"]):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return record


def effective_policy(value, record):
    """Merge a validated overlay over the operator policy for the next order.

    Only OVERLAY_FIELDS can change, the operator capital ceiling is enforced, and
    an overlay that fails validation is ignored instead of blocking the gate.
    """
    if not record:
        return value, None
    merged = dict(value)
    params = record.get("params") or {}
    for field in OVERLAY_FIELDS:
        if field in params:
            merged[field] = params[field]
    merged["pilot_capital_usdt"] = min(float(merged["pilot_capital_usdt"]),
                                       float(value["max_capital_usdt"]))
    try:
        return validate(merged), record.get("suggestion_id")
    except ValueError:
        return value, None


def inst_type(value):
    return "SPOT" if value["algo_ord_type"] == "grid" else "SWAP"


def _snap(price, tick, rounding):
    tick = dec(tick)
    if tick <= 0:
        raise ValueError("invalid tickSz")
    return (dec(price) / tick).to_integral_value(rounding=rounding) * tick


def build_request(value, price, instrument, client_id):
    """Deterministic request body. Never called with a live exchange handle."""
    if not math.isfinite(price) or price <= 0:
        raise ValueError("invalid price")
    tick = dec(instrument["tickSz"])
    min_px = _snap(float(price) * (1 - value["lower_pct"]), tick, ROUND_DOWN)
    max_px = _snap(float(price) * (1 + value["upper_pct"]), tick, ROUND_UP)
    sl_px = _snap(float(min_px) * (1 - value["sl_buffer_pct"]), tick, ROUND_DOWN)
    if min_px <= 0 or sl_px <= 0:
        raise ValueError("grid bounds collapse below tickSz")
    if max_px <= min_px:
        raise ValueError("grid bounds are inverted")
    if (max_px - min_px) / dec(value["grid_num"]) < tick:
        raise ValueError("grid spacing is below tickSz; raise grid_num range or lower grid_num")
    body = {"instId": value["symbol"], "algoOrdType": value["algo_ord_type"],
            "maxPx": str(max_px), "minPx": str(min_px), "gridNum": str(value["grid_num"]),
            "runType": value["run_type"], "slTriggerPx": str(sl_px), "algoClOrdId": client_id}
    if value["algo_ord_type"] == "grid":
        # Spot grid invests quote currency; baseSz is deliberately not used.
        body["quoteSz"] = str(dec(value["pilot_capital_usdt"]))
    else:
        body.update({"sz": str(dec(value["pilot_capital_usdt"])), "lever": str(value["lever"]),
                     "direction": "neutral", "basePos": "false"})
    return {"body": body, "min_px": str(min_px), "max_px": str(max_px),
            "stop_px": str(sl_px), "capital_usdt": value["pilot_capital_usdt"]}


def snapshot_state(store, exchange, config, value, now=None):
    """Read-only facts shared by plan/open/stop/status."""
    view = gate_view(store.get("regime", "latest"), now)
    instrument = next((row for row in exchange.instruments(inst_type(value))
                       if row["instId"] == value["symbol"]), None)
    if instrument is None:
        raise ValueError("grid symbol is not a live instrument: " + value["symbol"])
    ticker = exchange.ticker(value["symbol"])
    bid, ask, last = quote(ticker, {**config, "max_spread_pct": value["max_spread_pct"]})
    account = exchange.account()
    grids = exchange.grid_pending(value["algo_ord_type"], value["symbol"])
    active = [item for item in store.all("execution") if item.get("state") != "closed"]
    return {"regime": view, "instrument": instrument, "bid": bid, "ask": ask, "price": last,
            "equity": float(account["equity"]), "available": float(account["available"]),
            "grids": grids, "active_v2": [item.get("id") for item in active],
            "halt": store.get("runtime", "halt")}


def decide(state, value):
    """Pure decision function: (action, reason)."""
    if not value["enabled"]:
        return "disabled", "pilot disabled in state/grid.json"
    if state["grids"]:
        if state["regime"]["fresh"] and state["regime"]["label"] in value["close_regimes"]:
            return "stop", "regime " + str(state["regime"]["label"]) + " closes the grid"
        return "hold", "a grid for this symbol is already pending"
    if not state["regime"]["fresh"]:
        return "hold", "regime is " + str(state["regime"]["state"])
    if state["regime"]["label"] not in value["open_regimes"]:
        return "hold", "regime " + str(state["regime"]["label"]) + " is not an open regime"
    if value["require_v2_flat"] and state["active_v2"]:
        return "hold", "v2 execution is active"
    if value["require_v2_flat"] and state["halt"]:
        return "hold", "v2 circuit breaker is set"
    if state["equity"] < value["min_equity_usdt"]:
        return "hold", "equity below grid.min_equity_usdt"
    if min(state["equity"], state["available"]) < value["pilot_capital_usdt"]:
        return "hold", "insufficient available equity for the pilot capital"
    return "open", "flat regime and v2 slot free"


def plan(store, exchange, config, value, now=None):
    # Local facts first: a disabled pilot or an unusable regime needs no exchange
    # call at all, so the default-off configuration is safe to run offline.
    if not value["enabled"]:
        return {"action": "disabled", "reason": "pilot disabled in state/grid.json",
                "live_enabled": live_enabled(), "policy_enabled": False}
    view = gate_view(store.get("regime", "latest"), now)
    if not view["fresh"]:
        return {"action": "hold", "reason": "regime is " + str(view["state"]),
                "regime": view, "live_enabled": live_enabled(), "policy_enabled": True}
    state = snapshot_state(store, exchange, config, value, now)
    action, reason = decide(state, value)
    effective, suggestion_id = effective_policy(value, overlay(store, value, now))
    client_id = uuid.uuid4().hex
    result = {"action": action, "reason": reason, "regime": state["regime"],
              "price": state["price"], "equity": state["equity"],
              "pending_grids": len(state["grids"]), "active_v2": state["active_v2"],
              "live_enabled": live_enabled(), "policy_enabled": value["enabled"],
              "suggestion_id": suggestion_id,
              "effective": {field: effective[field] for field in OVERLAY_FIELDS}}
    if action == "open":
        result["request"] = build_request(effective, state["price"], state["instrument"], client_id)
        result["algo_cl_ord_id"] = client_id
    return result


def write_row(response):
    """The single row of a write response, whether or not the envelope was unwrapped.

    `okx` unwraps write responses (see `place_order`), but this path must never raise
    after the exchange has accepted an order: on 2026-09-14 a list-shaped create
    response crashed the open between the write and the record update, leaving the
    local record `requested` while the exchange already ran the grid.
    """
    if isinstance(response, list):
        response = response[0] if response else {}
    return response or {}


def open_grid(store, exchange, config, value, now=None, confirm=False):
    prepared = plan(store, exchange, config, value, now)
    if prepared["action"] != "open":
        store.event("grid_open_skipped", {"action": prepared["action"], "reason": prepared["reason"]})
        return prepared
    if not confirm:
        return {**prepared, "action": "refused", "reason": "open requires --confirm"}
    if not live_enabled():
        return {**prepared, "action": "refused",
                "reason": "open requires TRADING_GRID_ENABLE_LIVE=YES"}
    client_id = prepared["algo_cl_ord_id"]
    record = {"id": client_id, "created_at": utcnow(), "state": "requested",
              "symbol": value["symbol"], "algo_ord_type": value["algo_ord_type"],
              "plan": prepared["request"], "policy": value, "regime": prepared["regime"],
              "effective": prepared["effective"], "suggestion_id": prepared["suggestion_id"],
              "capital_usdt": prepared["effective"]["pilot_capital_usdt"]}
    # Persist the intent before the network request so an unknown result is
    # always reconcilable by client ID.
    store.put("grid", client_id, record)
    store.event("grid_intent", record)
    try:
        response = exchange.grid_create(prepared["request"]["body"])
    except UnknownResult as exc:
        record.update(state="unknown", error=str(exc)[:300], at=utcnow())
        store.put("grid", client_id, record)
        store.event("grid_unknown", record)
        emit(store, "critical", "grid_write_unknown",
             "grid create result is unresolved; reconcile by client ID, never resubmit",
             {"algo_cl_ord_id": client_id, "symbol": value["symbol"], "error": str(exc)[:300]})
        return {**prepared, "action": "unknown", "record": record}
    except ExchangeError as exc:
        record.update(state="rejected", error=str(exc)[:300], at=utcnow())
        store.put("grid", client_id, record)
        store.event("grid_rejected", record)
        return {**prepared, "action": "rejected", "reason": str(exc)[:300], "record": record}
    row = write_row(response)
    record.update(state="running", response=row, at=utcnow(), algo_id=row.get("algoId"))
    store.put("grid", client_id, record)
    store.event("grid_opened", record)
    emit(store, "warning", "grid_opened", "grid pilot opened",
         {"algo_cl_ord_id": client_id, "algo_id": record.get("algo_id"),
          "symbol": value["symbol"], "capital_usdt": value["pilot_capital_usdt"]})
    return {**prepared, "action": "opened", "record": record}


def _final_pnl(exchange, algo_ord_type, algo_id):
    """Best-effort final PnL of a finished grid. Never raises: a missing history
    endpoint only means the record closes without a settled figure."""
    getter = getattr(exchange, "grid_history", None)
    if getter is None or not algo_id:
        return None
    try:
        row = getter(algo_ord_type, algo_id)
    except Exception:
        return None
    if not row:
        return None
    try:
        grid_profit = float(row.get("gridProfit") or 0.0)
        float_profit = float(row.get("floatProfit") or 0.0)
    except (TypeError, ValueError):
        return None
    return {"state": row.get("state"), "grid_profit": grid_profit,
            "float_profit": float_profit, "total_pnl": grid_profit + float_profit,
            "pnl_ratio": row.get("pnlRatio"), "source": "okx.grid_history"}


def _converge_closed(store, value, algo_ids, reason):
    """Mark matching local live records closed once the exchange confirms this
    pilot is gone. Pure local bookkeeping: no exchange call, no order."""
    closed = []
    wanted = {str(item) for item in algo_ids if item}
    for record in store.all("grid"):
        if record.get("state") not in GRID_LIVE_STATES:
            continue
        if record.get("symbol") != value["symbol"]:
            continue
        if wanted and str(record.get("algo_id")) not in wanted:
            continue
        record.update(state="closed", closed_at=utcnow(), close_reason=reason)
        store.put("grid", record["id"], record)
        store.event("grid_closed_absent", record)
        closed.append({"id": record["id"], "algo_id": record.get("algo_id"),
                       "state": "closed", "close_reason": reason})
    return closed


def stop_grid(store, exchange, config, value, algo_id=None, confirm=False, now=None):
    state = snapshot_state(store, exchange, config, value, now)
    grids = state["grids"]
    if algo_id:
        grids = [row for row in grids if row.get("algoId") == algo_id]
        if not grids:
            # The exchange has no such grid: converge the local record instead of
            # leaving it live, so callers stop treating a finished pilot as open.
            closed = _converge_closed(store, value, [algo_id], GRID_CLOSED_ABSENT)
            return {"action": "refused", "reason": "no pending grid with algoId " + algo_id,
                    "closed": closed}
    if not grids:
        closed = _converge_closed(store, value, [], GRID_CLOSED_ABSENT)
        return {"action": "hold", "reason": "no pending grid to stop", "closed": closed}
    if not confirm:
        return {"action": "refused", "reason": "stop requires --confirm", "pending_grids": len(grids)}
    if not live_enabled():
        return {"action": "refused", "reason": "stop requires TRADING_GRID_ENABLE_LIVE=YES"}
    stopped = []
    for row in grids:
        body = {"algoId": row["algoId"], "instId": row.get("instId") or value["symbol"],
                "algoOrdType": value["algo_ord_type"], "stopType": value["stop_type"]}
        try:
            response = exchange.grid_stop(body)
        except UnknownResult as exc:
            store.event("grid_stop_unknown", {"body": body, "error": str(exc)[:300]})
            emit(store, "critical", "grid_stop_unknown",
                 "grid stop result is unresolved; reconcile before retrying",
                 {"algo_id": row["algoId"], "error": str(exc)[:300]})
            stopped.append({"algo_id": row["algoId"], "state": "unknown"})
            continue
        except ExchangeError as exc:
            store.event("grid_stop_rejected", {"body": body, "error": str(exc)[:300]})
            stopped.append({"algo_id": row["algoId"], "state": "rejected", "error": str(exc)[:300]})
            continue
        store.event("grid_stopped", {"body": body, "response": response})
        stopped.append({"algo_id": row["algoId"], "state": "stopped", "response": response})
        _converge_closed(store, value, [row["algoId"]], "stopped")
    return {"action": "stopped", "stopped": stopped, "regime": state["regime"]}


def sync(store, exchange, value):
    """Attach exchange algo IDs to local records and converge the finished ones.

    Never sends an order. A local record that still claims to be live while the
    exchange reports no pending grid for this symbol describes a pilot the
    exchange is already done with (protective stop, manual stop, or fill-out):
    it is marked `closed` with a best-effort settled PnL, because leaving it live
    makes every consumer of the `grid` objects misread it as a running pilot.
    """
    grids = exchange.grid_pending(value["algo_ord_type"], value["symbol"])
    by_client = {row.get("algoClOrdId"): row for row in grids if row.get("algoClOrdId")}
    by_algo = {row.get("algoId"): row for row in grids if row.get("algoId")}
    linked, unlinked, closed = [], [], []
    for record in store.all("grid"):
        match = by_client.get(record.get("id")) or by_algo.get(record.get("algo_id"))
        if match:
            if record.get("algo_id") != match.get("algoId") or record.get("state") != "running":
                record.update(state="running", algo_id=match.get("algoId"), synced_at=utcnow())
                store.put("grid", record["id"], record)
            linked.append({"id": record["id"], "algo_id": match.get("algoId"),
                           "state": match.get("state")})
            continue
        if record.get("state") in GRID_LIVE_STATES and record.get("symbol") == value["symbol"]:
            record.update(state="closed", closed_at=utcnow(), close_reason=GRID_CLOSED_ABSENT)
            final = _final_pnl(exchange, value["algo_ord_type"], record.get("algo_id"))
            if final:
                record["final"] = final
            store.put("grid", record["id"], record)
            store.event("grid_closed_absent", record)
            closed.append({"id": record["id"], "algo_id": record.get("algo_id"),
                           "state": "closed", "final": final})
    for client_id, row in by_client.items():
        if not store.get("grid", client_id):
            unlinked.append({"algo_cl_ord_id": client_id, "algo_id": row.get("algoId")})
    return {"pending": len(grids), "linked": linked, "unlinked": unlinked, "closed": closed}


def doctor(store, exchange, config, value):
    report = {"policy": value, "live_enabled": live_enabled(), "checks": {}}
    try:
        report["checks"]["policy"] = "ok"
    except ValueError as exc:
        report["checks"]["policy"] = str(exc)
    try:
        state = snapshot_state(store, exchange, config, value)
        report["checks"]["exchange"] = "ok"
        report["regime"] = state["regime"]
        report["instrument"] = {key: state["instrument"].get(key)
                                for key in ("instId", "tickSz", "lotSz", "minSz", "state")}
        report["pending_grids"] = state["grids"]
        report["equity"] = state["equity"]
        report["action"], report["reason"] = decide(state, value)
    except Exception as exc:
        report["checks"]["exchange"] = str(exc).splitlines()[0][:300]
        report["action"] = "error"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "status", "open", "stop", "sync", "doctor"])
    parser.add_argument("--algo-id", help="stop only this exchange algo order")
    parser.add_argument("--confirm", action="store_true",
                        help="required for open/stop in addition to TRADING_GRID_ENABLE_LIVE=YES")
    args = parser.parse_args()
    config = load_config()
    value = policy()
    store = Store()
    try:
        exchange = OKX(config)
        if args.command == "plan":
            result = plan(store, exchange, config, value)
        elif args.command == "open":
            result = open_grid(store, exchange, config, value, confirm=args.confirm)
        elif args.command == "stop":
            result = stop_grid(store, exchange, config, value, algo_id=args.algo_id,
                               confirm=args.confirm)
        elif args.command == "sync":
            result = sync(store, exchange, value)
        elif args.command == "doctor":
            result = doctor(store, exchange, config, value)
        else:
            result = {"records": store.all("grid"),
                      "pending": exchange.grid_pending(value["algo_ord_type"], value["symbol"])}
        print(canonical(result))
        if result.get("action") in ("refused", "rejected", "unknown", "error"):
            raise SystemExit(1)
    finally:
        store.close()


if __name__ == "__main__":
    main()
