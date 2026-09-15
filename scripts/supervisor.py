#!/usr/bin/env python3
"""CLI boundary between Hermes workers and the deterministic trading engine."""
import argparse
import math
import os
import threading
import time
import uuid
from pathlib import Path

from common import (ROOT, StateLockBusy, Store, canonical, digest, load_config,
                    read_json, save_json, state_lock, timestamp, utcnow)
from executor import Engine
from market import quote, signal, snapshot
from okx import OKX
from regime import assess
from risk_gate import evaluate, instrument_valid
from schema import PROPOSAL, VERDICT, validate
from stop_cooldown import evaluate as stop_cooldown_gate
from alert import emit
from strategy_registry import identity_drift, register, strategy_key


# A review sets `preparing`, drops the lock to collect evidence and then
# re-acquires it to move the record to `reviewing`. That second acquisition is
# not covered by the evidence try/except: a collision there used to kill the
# process with a traceback and strand the record in `preparing`. The Verifier
# monitor only surfaces `pending` proposals, so nothing retried it: the signal
# expired unused at its TTL, and while it sat in `preparing` it also counted as
# a cooldown source, blocking a fresh proposal for the same symbol/direction.
# Retry briefly, then reject the record explicitly instead of leaving it stuck.
REVIEW_LOCK_ATTEMPTS = 5
REVIEW_LOCK_RETRY_DELAY = 2.0


class Heartbeat:
    """Refresh process liveness independently of the serialized trading tick."""

    def __init__(self, root, poll_seconds, **fields):
        self.path = Path(root) / "state" / "health.json"
        self.interval = max(1, min(10, int(poll_seconds)))
        self.fields = {"ok": True, "pid": os.getpid(), **fields}
        self._fields_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def _write(self):
        with self._fields_lock:
            value = {**self.fields, "at": utcnow()}
        save_json(self.path, value)

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                self._write()
            except OSError:
                # A later refresh can recover from a transient filesystem error;
                # a persistent failure naturally becomes a stale heartbeat.
                continue

    def start(self):
        self._write()
        self._thread = threading.Thread(target=self._run, name="supervisor-heartbeat", daemon=True)
        self._thread.start()

    def finish(self, **fields):
        with self._fields_lock:
            self.fields.update(fields)
        self._stop.set()
        if self._thread:
            self._thread.join()
        self._write()


def finish_heartbeat(heartbeat, **fields):
    if heartbeat is None:
        return None
    try:
        heartbeat.finish(**fields)
    except OSError as exc:
        return str(exc)[:300]
    return None


def active_prompt_hash():
    return digest(Path(__file__).with_name("proposer_prompt.md").read_text(encoding="utf-8"))


def identity_message(config, drift):
    return ("strategy identity changed for %s:%s (%s); bump state/config.json strategy_version "
            "in the same commit before restarting the supervisor"
            % (config["strategy_id"], config["strategy_version"], ", ".join(drift["changed"])))


def strategy_identity_status(store, config):
    """Preflight: does the registered identity still match this checkout?

    Any change to a prompt, the feature version or the policy changes the
    identity hash. The registry is immutable by design, so the operator must bump
    `state/config.json` `strategy_version` in the same commit; otherwise every
    Supervisor process dies at startup (issue #19).
    """
    prompt_hash = active_prompt_hash()
    policy_hash = digest(config)
    registered = store.get("strategy", strategy_key(config["strategy_id"], config["strategy_version"]))
    drift = identity_drift(store, config["strategy_id"], config["strategy_version"],
                           prompt_hash, config["feature_version"], policy_hash)
    status = {"ok": drift is None, "strategy_id": config["strategy_id"],
              "strategy_version": config["strategy_version"],
              "feature_version": config["feature_version"], "prompt_hash": prompt_hash,
              "policy_hash": policy_hash, "registered": registered is not None,
              "drift": drift, "remedy": None}
    if drift:
        status["remedy"] = ("bump state/config.json strategy_version in the same commit as the "
                            "prompt/feature/policy change")
        status["message"] = identity_message(config, drift)
    return status


def register_active_strategy(store, config):
    """Register the active identity, or fail with an actionable error and alert."""
    prompt_hash = active_prompt_hash()
    policy_hash = digest(config)
    try:
        return register(store, config["strategy_id"], config["strategy_version"], prompt_hash,
                        config["feature_version"], policy_hash, "active")
    except ValueError as exc:
        drift = identity_drift(store, config["strategy_id"], config["strategy_version"],
                               prompt_hash, config["feature_version"], policy_hash)
        message = identity_message(config, drift) if drift else str(exc)
        emit(store, "critical", "strategy_identity_drift", message,
             {"strategy_id": config["strategy_id"], "strategy_version": config["strategy_version"],
              "changed": (drift or {}).get("changed"), "error": str(exc)[:300]})
        raise ValueError(message) from exc


def archive_inbox(root, path, folder):
    """Move an ingested mailbox file out of the hot inbox (issue #16).

    The SQLite `inbox` marker is the ingest record; the physical file is only a
    transport copy, so it is archived by UTC day instead of accumulating forever.
    """
    day = utcnow()[:10].replace("-", "")
    target = Path(root) / "archive" / "inbox" / day / folder / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target = target.with_name(path.stem + "-" + uuid.uuid4().hex[:8] + path.suffix)
    os.replace(path, target)
    return str(target.relative_to(Path(root)))


class Supervisor:
    def __init__(self, store, exchange, config):
        self.store, self.exchange, self.config = store, exchange, config
        self.candidate_symbols = tuple(config["symbols"])
        self.engine = Engine(store, exchange, config)
        # Ensure every live proposal has a registered immutable baseline identity.
        register_active_strategy(store, config)

    def seal_snapshot(self, symbol):
        if symbol not in self.config["symbols"]:
            raise ValueError("symbol not allowed")
        value = snapshot(self.exchange, symbol, self.config)
        self.store.put("snapshot", value["snapshot_id"], value, immutable=True)
        return value

    @staticmethod
    def _cooldown_source(record):
        """Return whether a proposal represents a real submitted signal for cooldown."""
        if record.get("state") in ("pending", "preparing", "reviewing", "approved"):
            return True
        # A final Verifier verdict represents a reviewed signal. Technical failures
        # before a verdict, including review timeouts, do not consume cooldown.
        return "verdict" in record

    def refresh_dynamic_symbols(self):
        """Remove instruments whose minimum order exceeds the current notional cap."""
        configured = set(self.candidate_symbols)
        try:
            equity = float(self.exchange.account()["equity"])
            cap = equity * float(self.config["max_notional_pct"])
            instruments = {i["instId"]: i for i in self.exchange.instruments()
                           if i["instId"] in configured and instrument_valid(i, {**self.config, "symbols": list(configured)})}
            prices = {}
            for ticker in self.exchange.tickers():
                if ticker.get("instId") not in configured:
                    continue
                try:
                    prices[ticker["instId"]] = quote(ticker, self.config)[2]
                except (KeyError, TypeError, ValueError):
                    # A malformed or stale ticker only disqualifies that symbol.
                    continue
            eligible = []
            for symbol, instrument in instruments.items():
                if symbol not in prices:
                    continue
                contract = float(instrument["ctVal"]) * float(instrument.get("ctMult") or 1)
                minimum = float(instrument["minSz"]) * contract * prices[symbol]
                if minimum <= cap:
                    eligible.append(symbol)
            self.config["symbols"] = sorted(eligible)
            return self.config["symbols"]
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            self.config["symbols"] = []
            return []

    def current_regime(self):
        """Assess and seal the deterministic market regime (issue #15, form A).

        Regime data is a risk input, not a safety gate: an unavailable or invalid
        reading degrades to a neutral multiplier instead of stopping trading.
        """
        try:
            value = assess(self.exchange, self.config)
        except Exception as exc:
            value = {"schema_version": 1, "created_at": utcnow(), "state": "unavailable",
                     "label": "unknown", "risk_multiplier": 1.0, "disabled_conditions": [],
                     "metrics": {}, "errors": [{"symbol": "*", "error": str(exc)[:300]}]}
            self.store.event("regime_error", value["errors"])
        self.store.put("regime", "latest", value)
        self.store.event("regime", value)
        return value

    def scan(self):
        self.refresh_dynamic_symbols()
        regime = self.current_regime()
        instruments = {i["instId"]: i for i in self.exchange.instruments() if instrument_valid(i, self.config)}
        eligible = []
        for ticker in self.exchange.tickers():
            symbol = ticker["instId"]
            if symbol not in instruments:
                continue
            try:
                _, _, last = quote(ticker, self.config)
                # SWAP volCcy24h is base currency, not contracts.
                volume = float(ticker["volCcy24h"])*last
                if math.isfinite(volume) and volume >= self.config["min_quote_volume_24h"]:
                    eligible.append((volume, symbol))
            except (ValueError, KeyError):
                continue
        snapshots, skipped = [], []
        for _, symbol in sorted(eligible, reverse=True)[:self.config["scan_top_n"]]:
            try:
                s = self.seal_snapshot(symbol)
                projection = {k: v for k, v in s.items() if not k.startswith("candles_")}
                projection["instrument"] = instruments[symbol]
                projection["proposed_id"] = uuid.uuid4().hex
                projection["signals"] = {d: {c: signal(s, d, c) for c in "ABC"} for d in ("long", "short")}
                projection["regime"] = {"label": regime["label"],
                                        "risk_multiplier": regime["risk_multiplier"],
                                        "disabled_conditions": regime["disabled_conditions"]}
                snapshots.append(projection)
            except Exception as exc:
                skipped.append({"symbol": symbol, "reason": str(exc)})
        self.store.event("scan", {"symbols": [s["symbol"] for s in snapshots], "skipped": skipped,
                                  "regime": regime["label"]})
        return {"policy": self.config, "regime": regime, "snapshots": snapshots, "skipped": skipped}

    def submit(self, proposal):
        validate(proposal, PROPOSAL)
        proposal.setdefault("strategy_version", self.config["strategy_version"])
        proposal.setdefault("feature_version", self.config["feature_version"])
        if (proposal["strategy_version"] != self.config["strategy_version"]
                or proposal["feature_version"] != self.config["feature_version"]):
            raise ValueError("proposal strategy identity does not match active policy")
        pid = proposal["proposal_id"]
        existing = self.store.get("proposal", pid)
        if existing:
            if existing["hash"] != digest(proposal):
                raise ValueError("immutable proposal ID already exists with different content")
            return existing
        s = self.store.get("snapshot", proposal["snapshot_id"])
        if not s:
            raise ValueError("snapshot must originate from supervisor scan")
        gate = evaluate(proposal, s["price"], self.config, s,
                        regime=self.store.get("regime", "latest"))
        record = {"proposal": proposal, "hash": digest(proposal), "policy_hash": digest(self.config),
                  "state": "pending" if gate["ok"] else "rejected", "gate": gate,
                  "regime": gate.get("regime"), "submitted_at": time.time()}
        if self.engine.active() or self.store.get("runtime", "halt"):
            record.update(state="rejected", rejection="active_execution_or_halt")
        # Deterministic, model-free re-entry block after a protective stop (issue #26).
        stop_gate = stop_cooldown_gate(self.store, proposal, self.config)
        if stop_gate.get("blocked"):
            record.update(state="rejected", rejection="stop_out_cooldown",
                          stop_out_cooldown=stop_gate)
        for previous in self.store.all("proposal"):
            if not self._cooldown_source(previous):
                continue
            old = previous["proposal"]
            if (time.time()-previous["submitted_at"] < self.config["cooldown_seconds"]
                    and old["symbol"] == proposal["symbol"] and old["direction"] == proposal["direction"]):
                # A cooldown rejection never entered the review lifecycle and must
                # not become the source of another cooldown window.
                record.update(state="rejected", rejection="symbol_direction_cooldown")
        self.store.put("proposal", pid, record, immutable=True)
        return record

    def pending(self):
        self.expire()
        return [p["proposal"]["proposal_id"] for p in self.store.all("proposal") if p["state"] == "pending"]

    def expire(self):
        for record in self.store.all("proposal"):
            p = record["proposal"]
            reason = None
            if record["state"] in ("pending", "preparing", "reviewing", "approved") and time.time()-timestamp(p["created_at"]) >= self.config["proposal_ttl_seconds"]:
                reason = "proposal_expired"
            if record["state"] == "reviewing" and time.time()-record["review_started_at"] >= self.config["review_timeout_seconds"]:
                reason = "review_timeout"
            if record["state"] == "approved" and time.time()-record["approved_at"] >= self.config["approval_ttl_seconds"]:
                reason = "approval_expired"
            if reason:
                record.update(state="rejected", rejection=reason)
                self.store.put("proposal", p["proposal_id"], record)
                self.store.event("rejected", {"proposal_id": p["proposal_id"], "reason": reason})

    def review(self, pid):
        with state_lock(self.store.root, attempts=REVIEW_LOCK_ATTEMPTS,
                        delay=REVIEW_LOCK_RETRY_DELAY):
            self.expire()
            record = self.store.get("proposal", pid)
            if not record or record["state"] != "pending":
                raise ValueError("proposal is not pending")
            record["state"] = "preparing"
            self.store.put("proposal", pid, record)
        # Fetch independently; the 90-second reasoning deadline starts after evidence preparation.
        try:
            s = self.seal_snapshot(record["proposal"]["symbol"])
            gate = evaluate(record["proposal"], s["price"], self.config, s,
                            regime=self.store.get("regime", "latest"))
        except Exception:
            record.update(state="rejected", rejection="review_data_unavailable")
            self.store.put("proposal", pid, record)
            raise
        if not gate["ok"]:
            record.update(state="rejected", rejection="review_gate", gate=gate)
            self.store.put("proposal", pid, record)
            return record
        try:
            with state_lock(self.store.root, attempts=REVIEW_LOCK_ATTEMPTS,
                            delay=REVIEW_LOCK_RETRY_DELAY):
                current = self.store.get("proposal", pid)
                if current["state"] != "preparing":
                    raise ValueError("review expired during evidence preparation")
                record.update(state="reviewing", review_id=uuid.uuid4().hex, review_started_at=time.time(),
                              review_snapshot_id=s["snapshot_id"])
                self.store.put("proposal", pid, record)
        except StateLockBusy as exc:
            # Fail closed: a record left in `preparing` is invisible to the monitor,
            # consumes the symbol/direction cooldown and loses the signal silently
            # when its TTL expires. Reject it explicitly instead.
            current = self.store.get("proposal", pid)
            if current and current.get("state") == "preparing":
                current.update(state="rejected", rejection="review_lock_busy")
                self.store.put("proposal", pid, current)
                self.store.event("review_lock_busy", {"proposal_id": pid,
                                                      "symbol": current["proposal"]["symbol"],
                                                      "attempts": REVIEW_LOCK_ATTEMPTS})
                emit(self.store, "warning", "review_lock_busy",
                     "verifier review could not re-acquire the runtime lock; proposal failed closed",
                     {"proposal_id": pid, "attempts": REVIEW_LOCK_ATTEMPTS})
            raise ValueError("review lock busy: proposal was rejected as review_lock_busy; treat it as unavailable and skip") from exc
        return {"proposal": record["proposal"], "proposal_hash": record["hash"], "review_id": record["review_id"],
                "independent_snapshot": s, "gate": gate, "policy": self.config}

    def verdict(self, value):
        validate(value, VERDICT)
        self.expire()
        record = self.store.get("proposal", value["proposal_id"])
        if not record or record["state"] != "reviewing":
            raise ValueError("no live review; expired/rejected decisions cannot be revived")
        if value["proposal_hash"] != record["hash"] or value["review_id"] != record["review_id"]:
            raise ValueError("review/hash mismatch")
        if value["decision"] == "pass" and value["reason_codes"] != ["no_objection"]:
            raise ValueError("pass requires no_objection only")
        if value["decision"] == "reject" and (not value["reason_codes"] or "no_objection" in value["reason_codes"]):
            raise ValueError("reject requires a rejection reason")
        record["verdict"] = value
        record["state"] = "approved" if value["decision"] == "pass" else "rejected"
        record["approved_at"] = time.time()
        self.store.put("proposal", value["proposal_id"], record)
        self.store.event("verdict", value)
        return record

    def _archive_inbox(self, path, folder):
        return archive_inbox(self.store.root, path, folder)

    def ingest(self):
        # Runtime alone accepts mailbox data. Malformed files are quarantined, never interpreted.
        archived = []
        for folder, handler in (("proposals", self.submit), ("verdicts", self.verdict)):
            for path in sorted((self.store.root / folder).glob("*.json")):
                marker = self.store.get("inbox", folder + "/" + path.name)
                if marker:
                    continue
                try:
                    result = handler(read_json(path))
                    state = result["state"]
                except Exception as exc:
                    state = "quarantined: " + str(exc).splitlines()[0]
                archived_path = None
                try:
                    archived_path = self._archive_inbox(path, folder)
                    archived.append(archived_path)
                except OSError as exc:
                    self.store.event("inbox_archive_failed",
                                     {"path": folder + "/" + path.name, "reason": str(exc)[:300]})
                self.store.put("inbox", folder + "/" + path.name,
                               {"at": utcnow(), "result": state, "archived": archived_path}, immutable=True)
                self.store.event("inbox", {"path": folder + "/" + path.name, "result": state,
                                           "archived": archived_path})
        return archived

    def tick(self):
        self.ingest()
        self.expire()
        if self.engine.active():
            return self.engine.tick()
        for record in self.store.all("proposal"):
            if record["state"] == "approved":
                try:
                    s = self.store.get("snapshot", record["review_snapshot_id"])
                    self.engine.start(record, s)
                    return self.engine.tick()
                except Exception as exc:
                    # Once an entry intent exists its slot must remain reserved for reconciliation.
                    if not self.engine.active():
                        record.update(state="rejected", rejection="entry_preflight: " + str(exc))
                        self.store.put("proposal", record["proposal"]["proposal_id"], record)
                    raise
        return self.engine.tick()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["scan", "pending", "review", "submit", "verdict", "ingest", "tick", "run", "status", "halt", "clear", "regime", "preflight", "schema", "doctor"])
    parser.add_argument("argument", nargs="?")
    args = parser.parse_args()
    config = load_config()
    if args.command == "schema":
        print(canonical(VERDICT if args.argument == "verdict" else PROPOSAL))
        return
    store = Store()
    try:
        if args.command == "preflight":
            # Runs before any Supervisor construction so a drifted strategy
            # identity is reported instead of crashing every cron tick (#19).
            status = strategy_identity_status(store, config)
            print(canonical(status), flush=True)
            raise SystemExit(0 if status["ok"] else 1)
        supervisor = Supervisor(store, OKX(config), config)
        while True:
            heartbeat = None
            try:
                # Slow public-data collection must never hold the trading engine lock.
                if args.command in ("scan", "review", "regime"):
                    if args.command == "regime":
                        result = supervisor.current_regime()
                    else:
                        result = supervisor.scan() if args.command == "scan" else supervisor.review(args.argument)
                    print(canonical(result), flush=True)
                    break
                command = args.command
                if command in ("tick", "run"):
                    heartbeat = Heartbeat(ROOT, config["poll_seconds"], state="running",
                                          halt=store.get("runtime", "halt"))
                    heartbeat.start()
                with state_lock():
                    if command == "scan":
                        result = supervisor.scan()
                    elif command == "pending":
                        result = supervisor.pending()
                    elif command == "review":
                        result = supervisor.review(args.argument)
                    elif command in ("submit", "verdict"):
                        result = getattr(supervisor, command)(read_json(args.argument))
                    elif command == "ingest":
                        supervisor.ingest()
                        result = {"pending": supervisor.pending()}
                    elif command in ("tick", "run"):
                        result = supervisor.tick()
                    elif command == "halt":
                        supervisor.engine.halt(args.argument or "operator halt")
                        result = {"halt": True}
                    elif command == "clear":
                        previous = store.get("runtime", "halt")
                        store.remove("runtime", "halt")
                        store.event("halt_cleared", {"previous": previous, "by": "operator"})
                        result = {"halt": store.get("runtime", "halt"), "cleared": previous}
                    elif command == "doctor":
                        exchange = supervisor.exchange
                        result = {"mode": config["mode"], "account": exchange.account(), "positions": exchange.positions(),
                                  "open_orders": exchange.pending_orders(), "algo_orders": exchange.algos(),
                                  "instruments": [i["instId"] for i in exchange.instruments() if instrument_valid(i, config)]}
                    else:
                        result = {"mode": config["mode"], "active": supervisor.engine.active(), "halt": store.get("runtime", "halt"),
                                  "proposals": [{"id": r["proposal"]["proposal_id"], "state": r["state"], "rejection": r.get("rejection")} for r in store.all("proposal")]}
                if heartbeat:
                    heartbeat_error = finish_heartbeat(
                        heartbeat, state=result.get("state"), halt=store.get("runtime", "halt"))
                    heartbeat = None
                    if heartbeat_error:
                        raise OSError("heartbeat update failed: " + heartbeat_error)
                print(canonical(result), flush=True)
            except StateLockBusy as exc:
                if args.command not in ("tick", "run"):
                    raise
                result = {"state": "deferred", "reason": str(exc)}
                store.event("tick_deferred", result)
                if heartbeat:
                    heartbeat_error = finish_heartbeat(
                        heartbeat, state="deferred", halt=store.get("runtime", "halt"))
                    heartbeat = None
                    if heartbeat_error:
                        result["heartbeat_error"] = heartbeat_error
                print(canonical(result), flush=True)
            except Exception as exc:
                if heartbeat:
                    finish_heartbeat(heartbeat, ok=False, state="failed", error=str(exc)[:300])
                    heartbeat = None
                if args.command != "run":
                    raise
                emit(store, "critical", "supervisor_loop", "supervisor tick failed", {"error": str(exc)[:300]})
                supervisor.engine.halt("supervisor tick failed")
                print(canonical({"error": str(exc), "at": utcnow()}), flush=True)
            if args.command != "run":
                break
            time.sleep(config["poll_seconds"])
    finally:
        store.close()


if __name__ == "__main__":
    main()
