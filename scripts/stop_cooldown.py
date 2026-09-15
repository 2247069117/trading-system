#!/usr/bin/env python3
"""Deterministic stop-out cooldown.

A symbol that just took our protective stop is not re-entered immediately. The
stop firing is evidence that the setup was invalidated, and the minutes right
after it are exactly when a re-entry is most likely to be a whipsaw. The rule is
read-only and model-free: it inspects local execution records only and never
consults a price feed, a report or an agent.

Stop-outs are classified from evidence rather than from one string. The executor
records `stop_loss` when its own soft stop fires, but when the exchange-native
stop triggers first the position is simply gone on the next tick and the
execution closes as `exchange_flat` with no strategy-issued close order. Both
real stop-outs in this deployment took that second path, so a classifier that
only matched `stop_loss` would have blocked nothing.

Deliberately NOT a stop-out:

- a close the strategy itself issued (`tp1`, `tp2`, `time_reduce`, `time_close`,
  `circuit_breaker`, `daily_drawdown`, `unprotected`): the strategy left on its
  own terms, including the fail-closed `unprotected` close, whose cause is a
  protection failure rather than a market event;
- `emergency`, the 3%-adverse-move kill switch: it is a volatility circuit
  breaker, not a statement about the thesis, and it is already followed by the
  halt/heartbeat recovery path. Widening the block to it would suppress trades
  whose thesis was never invalidated.
"""
import time

# Exit reasons that are unambiguously a protective stop.
DIRECT_STOP_REASONS = {"stop_loss"}
# Exit reasons a strategy-issued order can carry. Their presence means the
# strategy closed the position itself.
STRATEGY_CLOSE_REASONS = {"tp1", "tp2", "time_reduce", "time_close",
                          "circuit_breaker", "daily_drawdown", "unprotected"}
DEFAULT_STOP_OUT_COOLDOWN_SECONDS = 14400


def _closing_orders(execution):
    return {order.get("reason") for order in (execution.get("orders") or []) if order.get("reason")}


def classify(execution, result=None):
    """Classify one closed execution as a stop-out, with its evidence.

    Returns `{"stop_out": bool, "evidence": str, "symbol": str, "direction": str,
    "closed_at": float}`.

    `closed_at` is the execution's own close time: that is when the engine saw the
    position flat (within one `poll_seconds` of the actual stop). The settled
    trade result's timestamp is settlement bookkeeping and can lag by up to
    `settlement_gap_seconds`, so it is only a fallback.
    """
    result = result or {}
    reason = result.get("exit_reason") or execution.get("exit_reason") or "unknown"
    issued = _closing_orders(execution)
    strategy_closes = issued & STRATEGY_CLOSE_REASONS
    if reason in DIRECT_STOP_REASONS:
        stop_out, evidence = True, "executor_stop"
    elif reason == "exchange_flat" and not strategy_closes:
        stop_out, evidence = True, "exchange_native_stop"
    elif reason == "exchange_flat":
        # A partial strategy close (tp1 / time_reduce) followed by flat: the
        # remainder may have been stopped, but the fills that would say so are
        # not in this record. Not blocking is the conservative default.
        stop_out, evidence = False, "exchange_flat_partial_strategy_close"
    else:
        stop_out, evidence = False, "strategy_close:" + str(reason)
    closed_at = _epoch(execution.get("closed_at"))
    if closed_at is None:
        closed_at = _epoch(result.get("closed_at"))
    if closed_at is None:
        closed_at = _epoch(execution.get("created_at")) or 0.0
    proposal = execution.get("proposal") or {}
    return {"stop_out": stop_out, "evidence": evidence,
            "symbol": proposal.get("symbol") or result.get("symbol"),
            "direction": proposal.get("direction") or result.get("direction"),
            "closed_at": closed_at, "exit_reason": reason,
            "execution_id": execution.get("id")}


def _epoch(value):
    """Seconds since the epoch from an epoch number or an ISO timestamp."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from common import timestamp
        return timestamp(str(value))
    except (ValueError, TypeError):
        return None


def history(store):
    """Every classified execution, newest first."""
    results = {record.get("proposal_id"): record for record in store.all("trade_result")}
    closed = [execution for execution in store.all("execution")
              if execution.get("state") == "closed" or execution.get("exit_reason")]
    values = [classify(execution, results.get(execution.get("proposal_id"))) for execution in closed]
    return sorted(values, key=lambda value: value["closed_at"], reverse=True)


def latest_stop_out(store, symbol, now=None):
    """The most recent stop-out for one symbol, or None.

    The block is per symbol, not per symbol+direction: the existing
    `cooldown_seconds` rule already covers a same-direction retry, and after a
    stop the deterministic gate has no independent read that separates a clean
    reversal from a whipsaw. The direction and the evidence are recorded so an
    operator can narrow the rule later.
    """
    for value in history(store):
        if value["symbol"] == symbol and value["stop_out"]:
            return value
    return None


def window(config):
    """Configured cooldown length in seconds; 0 disables the rule."""
    raw = config.get("stop_out_cooldown_seconds", DEFAULT_STOP_OUT_COOLDOWN_SECONDS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_STOP_OUT_COOLDOWN_SECONDS
    return max(0, value)


def evaluate(store, proposal, config, now=None):
    """Gate one proposal. `blocked` is False whenever the rule is disabled."""
    now = time.time() if now is None else now
    seconds = window(config)
    if seconds <= 0:
        return {"blocked": False, "reason": "stop_out_cooldown_disabled", "stop_out": None}
    stop = latest_stop_out(store, proposal.get("symbol"))
    if not stop:
        return {"blocked": False, "reason": "no_stop_out_on_record", "stop_out": None}
    age = now - stop["closed_at"]
    if age >= seconds:
        return {"blocked": False, "reason": "stop_out_cooldown_elapsed", "stop_out": stop,
                "age_seconds": age, "cooldown_seconds": seconds}
    return {"blocked": True, "reason": "stop_out_cooldown", "stop_out": stop,
            "age_seconds": age, "cooldown_seconds": seconds,
            "detail": ("%s was stopped out %d minutes ago (%s); the stop-out cooldown is %d minutes"
                       % (stop["symbol"], age // 60, stop["evidence"], seconds // 60))}
