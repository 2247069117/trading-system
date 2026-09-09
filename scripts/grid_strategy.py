#!/usr/bin/env python3
"""Grid Strategist: advisory, low-frequency LLM layer for the grid pilot (#21).

The strategist never places, cancels or sizes anything. It is woken only when the
deterministic gate is already ready to open a grid, produces a schema-validated
parameter suggestion, and stores it as an overlay that `grid.py` may apply to the
next open. The overlay is applied only when `state/grid.json` has
`strategist_enabled: true`, it can never touch a gate field, and a real order
still needs the deterministic gate plus a human `--confirm`.

The strategist prompt is advisory: it is hashed into every suggestion for
traceability but is deliberately NOT part of the registered strategy identity, so
editing it does not require a `strategy_version` bump (issue #19).
"""
import argparse
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from analytics import summarize
from common import ROOT, Store, canonical, digest, load_config, read_json, save_json, utcnow
from grid import OVERLAY_FIELDS, effective_policy, plan, policy, snapshot_state
from okx import OKX
from schema import validate
from supervisor import archive_inbox

PROMPT_FILE = "grid_strategist_prompt.md"
SUGGESTION = {
    "$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "suggestion_id", "created_at", "symbol", "action",
                 "upper_pct", "lower_pct", "grid_num", "pilot_capital_usdt",
                 "reasoning", "counter_evidence"],
    "properties": {
        "schema_version": {"const": 1},
        "suggestion_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
        "created_at": {"type": "string", "format": "date-time"},
        "symbol": {"type": "string", "pattern": "^[A-Z0-9]+-USDT(-SWAP)?$"},
        "action": {"enum": ["open", "hold"]},
        "upper_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        "lower_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 0.5},
        "grid_num": {"type": "integer", "minimum": 2, "maximum": 170},
        "pilot_capital_usdt": {"type": "number", "exclusiveMinimum": 0, "maximum": 100},
        "reasoning": {"type": "string", "minLength": 1, "maxLength": 4000},
        "counter_evidence": {"type": "array", "minItems": 1, "maxItems": 12,
                             "items": {"type": "string", "minLength": 1, "maxLength": 1000}},
    },
}


def prompt_hash():
    return digest(Path(__file__).with_name(PROMPT_FILE).read_text(encoding="utf-8"))


def context(store, exchange, config, value, now=None):
    """Deterministic evidence bundle handed to the strategist; no model calls."""
    state = snapshot_state(store, exchange, config, value, now)
    price = float(state["price"])
    return {"schema_version": 1, "generated_at": utcnow(), "policy": value,
            "regime": state["regime"], "regime_record": store.get("regime", "latest"),
            "market": {"symbol": value["symbol"], "bid": state["bid"], "ask": state["ask"],
                       "last": price,
                       "spread_pct": (float(state["ask"]) - float(state["bid"])) / price},
            "instrument": {key: state["instrument"].get(key)
                           for key in ("instId", "tickSz", "lotSz", "minSz", "state")},
            "equity": state["equity"], "available": state["available"],
            "v2": {"active_executions": state["active_v2"], "halt": state["halt"],
                   "analytics": summarize(store)},
            "pending_grids": state["grids"], "grid_history": store.all("grid")[-10:],
            "current_effective": {field: value[field] for field in OVERLAY_FIELDS},
            "strategist_prompt_hash": prompt_hash()}


def wake(store, exchange, config, value, now=None):
    """Should Hermes wake the strategist? Zero tokens when the answer is no."""
    prepared = plan(store, exchange, config, value, now)
    if prepared["action"] != "open":
        return {"wake": False, "reason": prepared["action"] + ": " + str(prepared["reason"]),
                "live_enabled": prepared.get("live_enabled"), "context": None}
    now = time.time() if now is None else now
    existing = store.get("grid_overlay", "latest")
    if existing and existing.get("base_policy_hash") == digest(value):
        try:
            if now <= _epoch(existing["expires_at"]):
                return {"wake": False, "reason": "a fresh strategist overlay already exists",
                        "context": None}
        except (KeyError, TypeError, ValueError):
            pass
    return {"wake": True, "reason": "deterministic gate is ready to open a grid",
            "overlay_will_apply": value["strategist_enabled"],
            "context": context(store, exchange, config, value, now)}


def _epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def ingest(store, exchange, config, value, suggestion, source=None, source_path=None, now=None):
    """Validate a strategist suggestion and, if the gate is open, seal an overlay."""
    now = time.time() if now is None else now
    key = suggestion.get("suggestion_id") if isinstance(suggestion, dict) else None
    if not isinstance(key, str) or len(key) != 32:
        key = digest(suggestion)[:32]
    existing = store.get("grid_suggestion", key)
    if existing:
        return {**existing, "duplicate": True}
    try:
        validate(suggestion, SUGGESTION)
    except Exception as exc:
        record = {"schema_version": 1, "suggestion_id": key, "state": "rejected",
                  "rejection": "invalid_schema: " + str(exc).splitlines()[0][:200],
                  "source": source, "received_at": utcnow(), "prompt_hash": prompt_hash()}
        store.put("grid_suggestion", key, record, immutable=True)
        store.event("grid_suggestion", record)
        return record
    if suggestion["symbol"] != value["symbol"]:
        raise ValueError("suggestion symbol does not match the configured grid symbol")
    prepared = plan(store, exchange, config, value, now)
    base = {"schema_version": 1, "suggestion_id": suggestion["suggestion_id"],
            "created_at": suggestion["created_at"], "symbol": suggestion["symbol"],
            "action": suggestion["action"], "reasoning": suggestion["reasoning"],
            "counter_evidence": suggestion["counter_evidence"],
            "prompt_hash": prompt_hash(), "source": source, "received_at": utcnow()}
    if prepared["action"] != "open":
        record = {**base, "state": "rejected", "rejection": "gate_" + prepared["action"],
                  "gate_reason": prepared["reason"]}
        store.put("grid_suggestion", suggestion["suggestion_id"], record, immutable=True)
        store.event("grid_suggestion", record)
        return record
    if suggestion["action"] == "hold":
        record = {**base, "state": "accepted_hold", "gate_reason": prepared["reason"]}
        store.put("grid_suggestion", suggestion["suggestion_id"], record, immutable=True)
        store.event("grid_suggestion", record)
        return record
    params = {field: suggestion[field] for field in OVERLAY_FIELDS}
    params["pilot_capital_usdt"] = min(float(params["pilot_capital_usdt"]),
                                       float(value["max_capital_usdt"]))
    overlay_record = {"schema_version": 1, "suggestion_id": suggestion["suggestion_id"],
                      "created_at": utcnow(), "expires_at": _iso(now + value["strategist_ttl_seconds"]),
                      "base_policy_hash": digest(value), "symbol": value["symbol"],
                      "params": params, "reasoning": suggestion["reasoning"],
                      "counter_evidence": suggestion["counter_evidence"],
                      "prompt_hash": prompt_hash()}
    merged, _ = effective_policy(value, overlay_record)
    if merged is value:
        record = {**base, "state": "rejected", "rejection": "invalid_parameters",
                  "gate_reason": "parameters fail grid policy validation"}
        store.put("grid_suggestion", suggestion["suggestion_id"], record, immutable=True)
        store.event("grid_suggestion", record)
        return record
    record = {**base, "state": "accepted", "params": params,
              "effective": {field: merged[field] for field in OVERLAY_FIELDS},
              "gate_reason": prepared["reason"], "expires_at": overlay_record["expires_at"]}
    store.put("grid_suggestion", suggestion["suggestion_id"], record, immutable=True)
    store.event("grid_suggestion", record)
    store.put("grid_overlay", "latest", overlay_record)
    store.event("grid_overlay", overlay_record)
    archived = _archive(store, source_path)
    return {**record, "overlay": overlay_record, **({"archived": archived} if archived else {})}


def _archive(store, source_path):
    if not source_path:
        return None
    path = Path(source_path)
    if not path.exists():
        return None
    try:
        return archive_inbox(store.root, path, "candidates")
    except OSError as exc:
        store.event("grid_suggestion_archive_failed",
                    {"path": str(path), "reason": str(exc)[:300]})
        return None


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def status(store, value, now=None):
    now = time.time() if now is None else now
    record = store.get("grid_overlay", "latest")
    fresh = False
    if record:
        try:
            fresh = now <= _epoch(record["expires_at"])
        except (KeyError, TypeError, ValueError):
            fresh = False
    return {"strategist_enabled": value["strategist_enabled"], "prompt_hash": prompt_hash(),
            "overlay": record, "overlay_fresh": fresh,
            "suggestions": store.all("grid_suggestion")[-10:]}


def clear(store):
    previous = store.get("grid_overlay", "latest")
    store.remove("grid_overlay", "latest")
    store.event("grid_overlay_cleared", {"previous": previous, "at": utcnow()})
    return {"cleared": previous is not None, "previous": previous}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["context", "wake", "ingest", "status", "clear"])
    parser.add_argument("argument", nargs="?", help="suggestion JSON path for ingest")
    parser.add_argument("--output", default=str(Path(ROOT) / "state" / "analytics" / "grid-strategist.json"))
    args = parser.parse_args()
    config = load_config()
    value = policy()
    store = Store()
    try:
        exchange = OKX(config)
        if args.command == "context":
            result = context(store, exchange, config, value)
        elif args.command == "wake":
            result = wake(store, exchange, config, value)
        elif args.command == "ingest":
            if not args.argument:
                raise SystemExit("ingest requires a suggestion JSON path")
            suggestion = read_json(args.argument)
            result = ingest(store, exchange, config, value, suggestion,
                            source=os.path.basename(args.argument),
                            source_path=args.argument)
            save_json(Path(args.output), result)
        elif args.command == "status":
            result = status(store, value)
        else:
            result = clear(store)
        print(canonical(result), flush=True)
        if result.get("state") in ("rejected",):
            raise SystemExit(1)
    finally:
        store.close()


if __name__ == "__main__":
    main()
