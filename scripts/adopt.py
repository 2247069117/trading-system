"""The missing final hop: turning an approved policy into the policy that actually runs.

The registry chain (`register` -> `score` -> `promote`) is bookkeeping. Nothing in the repo
writes `state/config.json` - `strategist.py` says so explicitly ("It never edits
`state/config.json`") - and the running system reads its policy from that file. So promoting
a challenger to `active` changes the label and nothing else, which is precisely why a frozen
strategy keeps running even after a change is approved.

`adopt` is that hop, and it is deliberately narrow:

  * only `TUNABLE` keys may change; a `FORBIDDEN` key (any risk ceiling, mode, ids) raises;
  * the resulting config must pass `common.validate_config`, so the same bounds the gate
    enforces apply here too;
  * the version becomes a NEW `baseline-N`; nothing is un-retired, because `promote` refuses
    retired versions by design and an append-only history is what makes the change auditable;
  * the superseded config is stashed first, so a rollback has something real to return to.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import ROOT, Store, canonical, digest, load_config, read_json, save_json, utcnow, validate_config
from strategy_registry import (list_strategies, promote, register, strategy_identity,
                               strategy_key)


def _config_path(store):
    return Path(store.root) / "state" / "config.json"


def next_version(config):
    """`baseline-N` -> `baseline-(N+1)`, the only naming the registry expects."""
    current = config.get("strategy_version") or "baseline-1"
    prefix, _, suffix = current.rpartition("-")
    if not prefix or not suffix.isdigit():
        raise ValueError("cannot derive the next version from " + current)
    return "%s-%d" % (prefix, int(suffix) + 1)


def tunable_keys(config, config_path=None):
    """The keys `adopt` is willing to write, read from the advisor's own whitelist."""
    sys.path.insert(0, str(Path(config_path).parent)) if config_path else None
    from strategist import FORBIDDEN, TUNABLE
    return TUNABLE, FORBIDDEN


def build_config(config, changes):
    """Apply `changes` to a copy of `config`, refusing anything outside the whitelist."""
    TUNABLE, FORBIDDEN = tunable_keys(config)
    unknown = [key for key in changes if key not in TUNABLE]
    if unknown:
        forbidden = [key for key in unknown if key in FORBIDDEN]
        raise ValueError("change touches a forbidden key: %s" % ", ".join(forbidden)
                         if forbidden else "change touches a non-tunable key: %s"
                         % ", ".join(unknown))
    candidate = dict(config)
    candidate.update(changes)
    identity_fields = ("strategy_id", "feature_version", "mode")
    for field in identity_fields:
        if candidate.get(field) != config.get(field):
            raise ValueError("adopt may not change " + field)
    candidate["strategy_version"] = next_version(config)
    return validate_config(candidate)


def adopt(store, config, changes, operator="auto-committee", reason="", activate=True):
    """Write an approved policy into the live config and register it as the new version."""
    candidate = build_config(config, changes)
    path = _config_path(store)
    previous = {"version": config["strategy_version"], "policy_hash": digest(config),
                "config": config, "at": utcnow(), "reason": reason}
    store.put("config_history", config["strategy_version"], previous)
    if path.exists():
        save_json(path.with_suffix(".json.bak-%s" % utcnow().replace(":", "")[:17]),
                  config)
    save_json(path, candidate)
    # The prompt hash is unchanged by a tunable edit; the policy hash is what moved.
    from supervisor import active_prompt_hash
    register(store, candidate["strategy_id"], candidate["strategy_version"],
             active_prompt_hash(), candidate["feature_version"], digest(candidate),
             "active" if activate else "shadow")
    store.event("strategy_adopted", {"version": candidate["strategy_version"],
                                     "from": config["strategy_version"],
                                     "operator": operator, "reason": reason,
                                     "changes": changes})
    return {"adopted": candidate["strategy_version"], "from": config["strategy_version"],
            "changes": changes, "policy_hash": digest(candidate)}


def rollback_config(store, version):
    """The stashed config for a superseded version, if we have it."""
    record = store.get("config_history", version)
    return (record or {}).get("config")


def status(store):
    rows = list_strategies(store)
    return {"strategies": rows,
            "active": [row["version"] for row in rows if row["status"] == "active"],
            "stashed_configs": sorted(row.get("version") for row in store.all("config_history"))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status", "adopt", "shadow-of"])
    parser.add_argument("--changes", help="JSON object of tunable key -> value")
    parser.add_argument("--operator", default="auto-committee")
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    store = Store(ROOT)
    try:
        if args.command == "status":
            value = status(store)
        else:
            changes = json.loads(args.changes or "{}")
            value = adopt(store, load_config(), changes, args.operator, args.reason)
        print(canonical(value))
    finally:
        store.close()
