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


def next_version(config, taken=()):
    """`baseline-N` -> the next `baseline-M` that is not already registered.

    Occupancy matters because `adopt` writes the config file BEFORE it registers the version,
    and a registered version's identity is immutable. On a collision `register` raises with
    the live file already naming the colliding version, so the next `supervisor.tick`
    re-registers that name, finds a mismatched identity and halts the pipeline. Measured
    2026-09-17: exactly that sequence took the system down for 7.5 hours. The Strategist
    stages `baseline-N+1` ahead of any promotion, so this collision is the normal case, not
    an edge case.
    """
    current = config.get("strategy_version") or "baseline-1"
    prefix, _, suffix = current.rpartition("-")
    if not prefix or not suffix.isdigit():
        raise ValueError("cannot derive the next version from " + current)
    number = int(suffix)
    taken = set(taken)
    while True:
        number += 1
        candidate = "%s-%d" % (prefix, number)
        if candidate not in taken:
            return candidate


def tunable_keys(config, config_path=None):
    """The keys `adopt` is willing to write, read from the advisor's own whitelist."""
    sys.path.insert(0, str(Path(config_path).parent)) if config_path else None
    from strategist import FORBIDDEN, TUNABLE
    return TUNABLE, FORBIDDEN


def build_config(config, changes, taken=()):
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
    candidate["strategy_version"] = next_version(config, taken)
    return validate_config(candidate)


def registered_versions(store, strategy_id):
    """Every version already claimed in the registry, so a bump cannot collide with one."""
    return {row.get("version") for row in store.all("strategy")
            if row.get("strategy_id") == strategy_id}


def adopt(store, config, changes, operator="auto-committee", reason="", activate=True):
    """Write an approved policy into the live config and register it as the new version."""
    candidate = build_config(config, changes, registered_versions(store, config["strategy_id"]))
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


def validate_staged(store, config, candidate):
    """Everything that can refuse a staged adoption, checked before anything is written.

    Split from the write on purpose. `autopromote.apply` must promote BEFORE the file
    changes: an adopted file whose promotion failed would make the live policy the promoted
    one anyway, because the supervisor re-registers whatever version the file names - a
    fail-OPEN path through the very gate that exists to stop it. So the order is
    validate -> promote -> write, and every predictable refusal has to happen here, or a
    refusal would leave the registry claiming a version the file does not run.
    """
    candidate = dict(candidate)
    validate_config(candidate)
    if candidate.get("strategy_id") != config.get("strategy_id"):
        raise ValueError("staged candidate belongs to a different strategy")
    if candidate.get("mode") != config.get("mode"):
        raise ValueError("adopt_staged may not change mode")
    version = candidate["strategy_version"]
    registered = store.get("strategy", strategy_key(candidate["strategy_id"], version))
    if not registered:
        raise ValueError("cannot adopt an unregistered version: " + str(version))
    if registered.get("policy_hash") != digest(candidate):
        raise ValueError("staged config does not match the registered policy for " + str(version))
    path = _config_path(store)
    if not path.exists():
        raise ValueError("cannot adopt a staged config: no live config to supersede")
    return candidate, path


def adopt_staged(store, config, candidate, operator="auto-committee", reason=""):
    """Write a staged candidate's policy as the live one, verbatim.

    This is the hop the registry chain cannot make: `register -> score -> promote` is pure
    bookkeeping, and the running system reads its policy from `state/config.json`. Without
    this, promoting a challenger changes a label and nothing else, and the next
    `supervisor.tick` re-registers the version the FILE names and retires the one just
    promoted, so the promotion is silently undone.

    The candidate config is written VERBATIM rather than re-derived from its `changes`:

    * the reviewer reviewed it and `replay` scored it, so writing anything else would make
      the score report describe a system that does not run;
    * re-applying `changes` onto the CURRENT config would silently produce a third policy
      if the live config drifted since staging - reintroducing live changes under a version
      whose evidence never included them.

    Status is NOT touched: that is `promote`'s job, and a second writer here could downgrade
    a version it just activated. This function verifies the registry already agrees with the
    file it is about to write, and refuses otherwise.
    """
    candidate, path = validate_staged(store, config, candidate)
    version = candidate["strategy_version"]
    previous = {"version": config["strategy_version"], "policy_hash": digest(config),
                "config": config, "at": utcnow(), "reason": reason}
    store.put("config_history", config["strategy_version"], previous)
    save_json(path.with_suffix(".json.bak-%s" % utcnow().replace(":", "")[:17]), config)
    save_json(path, candidate)
    store.event("strategy_adopted", {"version": version, "from": config["strategy_version"],
                                     "operator": operator, "reason": reason,
                                     "source": "staged_candidate",
                                     "policy_hash": digest(candidate)})
    return {"adopted": version, "from": config["strategy_version"],
            "policy_hash": digest(candidate),
            "changes": {key: candidate[key] for key in _tunable_keys()
                        if key in candidate and candidate.get(key) != config.get(key)}}


def _tunable_keys():
    """The advisor's whitelist, imported lazily so this module stays import-light."""
    import strategist
    return tuple(strategist.TUNABLE)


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
