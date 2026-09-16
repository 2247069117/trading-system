"""Strict JSON, portable process locking and durable local state."""
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import ratchet

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()


class StateLockBusy(OSError):
    """Another supervisor tick currently owns the runtime state lock."""


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timezone required")
    return dt.timestamp()


def _invalid(value):
    raise ValueError("non-finite JSON number: " + value)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: " + key)
        result[key] = value
    return result


def decode(text):
    return json.loads(text, parse_constant=_invalid, object_pairs_hook=_object)


def read_json(path):
    return decode(Path(path).read_text(encoding="utf-8"))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical(value) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _lock_stream(stream):
    """Take the non-blocking exclusive lock on an open runtime.lock stream."""
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        if not stream.read(1):
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_stream(stream):
    """Release the lock; the lock file itself is never deleted."""
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def state_lock(root=ROOT, attempts=1, delay=1.0):
    """Take the exclusive runtime state lock, retrying a transient collision.

    OS releases the advisory lock after a crash; never delete the lock file. The
    lock is neither reentrant nor blocking, so a caller that needs a *second*
    critical section (a review releases the lock while it collects evidence) can
    collide with a concurrent tick and would otherwise fail immediately. With
    `attempts` > 1 a collision is retried with a linearly growing `delay`
    (delay * attempt seconds) before StateLockBusy is raised; the default single
    attempt preserves the non-blocking behaviour every other caller relies on.
    """
    attempts = max(1, int(attempts))
    path = Path(root) / "state" / "runtime.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        for attempt in range(1, attempts + 1):
            try:
                _lock_stream(stream)
                break
            except OSError as exc:
                if attempt >= attempts:
                    raise StateLockBusy("runtime state lock is busy") from exc
                time.sleep(delay * attempt)
        try:
            yield
        finally:
            _unlock_stream(stream)


class Store:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "state" / "runtime.sqlite3", timeout=10)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS objects (
                kind TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, payload TEXT);
        """)

    def get(self, kind, key):
        row = self.db.execute("SELECT payload FROM objects WHERE kind=? AND id=?", (kind, key)).fetchone()
        return decode(row[0]) if row else None

    def put(self, kind, key, value, immutable=False):
        sql = "INSERT INTO objects VALUES (?,?,?)" if immutable else "INSERT OR REPLACE INTO objects VALUES (?,?,?)"
        with self.db:
            self.db.execute(sql, (kind, key, canonical(value)))

    def all(self, kind):
        return [decode(r[0]) for r in self.db.execute("SELECT payload FROM objects WHERE kind=? ORDER BY rowid", (kind,))]

    def remove(self, kind, key):
        """Delete one object. Used only for explicit operator or watchdog clears."""
        with self.db:
            self.db.execute("DELETE FROM objects WHERE kind=? AND id=?", (kind, key))

    def events(self, kind=None, limit=None):
        sql = "SELECT seq,at,kind,payload FROM events"
        args = []
        if kind:
            sql += " WHERE kind=?"
            args.append(kind)
        sql += " ORDER BY seq"
        if limit:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [{"seq": row[0], "at": row[1], "kind": row[2], "payload": decode(row[3])}
                for row in self.db.execute(sql, args)]

    def event(self, kind, value):
        with self.db:
            self.db.execute("INSERT INTO events(at,kind,payload) VALUES (?,?,?)", (utcnow(), kind, canonical(value)))

    def close(self):
        self.db.close()


def validate_config(config):
    """Reject a policy configuration that breaks the hard risk ceilings.

    Shared by `load_config` and by candidate staging, so a model-proposed
    configuration can never exceed the limits the live policy is bound by.
    """
    if config["version"] != 2 or config["mode"] not in ("demo", "live"):
        raise ValueError("version 2 config and explicit demo/live mode required")
    for key in ("max_risk_pct", "max_margin_pct", "max_notional_pct", "daily_drawdown_pct",
                "max_spread_pct", "slippage_pct", "taker_fee_pct", "max_friction_r"):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 1:
            raise ValueError("invalid config: " + key)
    if config["max_risk_pct"] > 0.005 or not 1 <= config["max_leverage"] <= 3:
        raise ValueError("risk ceiling is 0.5% equity; leverage ceiling is 3")
    if config["max_margin_pct"] > 0.3 or config["daily_drawdown_pct"] > 0.03:
        raise ValueError("margin ceiling 30%; daily drawdown ceiling 3%")
    if not 30 <= config["proposal_ttl_seconds"] <= 900 or not 1 <= config["poll_seconds"] <= 30:
        raise ValueError("invalid TTL or poll interval")
    if "profit_ratchet" in config and not isinstance(config["profit_ratchet"], bool):
        raise ValueError("config.profit_ratchet must be a boolean")
    # The expected-cost components. They are separate from `slippage_pct` on purpose:
    # that key is the IOC limit band (the worst price we permit), which is a guard, not
    # a cost. Billing the full band as expected cost vetoed live proposals with
    # `rr_too_low` because `calculate_rr` counts cost twice.
    #
    # Zero is permitted here, unlike the strictly-positive keys above: a measured zero
    # cost is a finding worth encoding, not a missing value.
    for key in ("expected_slippage_pct", "expected_funding_pct"):
        if key not in config:
            raise ValueError("invalid config: missing " + key)
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value) or not 0 <= value <= 0.01:
            raise ValueError("invalid config: " + key)
    # A calibrated cost model must not silently exceed the guard bound it replaces.
    if config.get("expected_slippage_pct", 0) > config["slippage_pct"]:
        raise ValueError("config.expected_slippage_pct may not exceed slippage_pct "
                         "(expected slippage cannot be worse than the band we permit)")
    # Validate the ratchet thresholds only when the ladder is on: a deployment that
    # never enables it must not be forced to carry these keys.
    if config.get("profit_ratchet"):
        value = ratchet.rules(config)
        if not 0 < value["breakeven_r"] <= value["lock_r"]:
            raise ValueError("invalid config: ratchet breakeven_r must be >0 and <= lock_r")
        if value["lock_profit_r"] <= 0:
            raise ValueError("invalid config: ratchet lock_profit_r must be > 0")
        # A stage-1 level at or below the entry price is not a breakeven stop, and a
        # buffer this large would park the stop above the market on a tight plan.
        if not 0 < value["buffer_pct"] <= 0.01:
            raise ValueError("invalid config: ratchet buffer_pct must be within 0..0.01")
        # A stage-1 stop that sits closer to entry than the modelled round trip books a
        # guaranteed net LOSS on every exit that reaches it - "breakeven" that is not
        # breakeven. Measured: a 0.002 buffer against a 0.0052 round trip turned all 151
        # stage-1 exits into losses averaging -0.42R, and 0 of them were net wins.
        # Same arithmetic as risk_gate.estimated_cost_fraction, spelled out here
        # because risk_gate imports this module and the reverse would be a cycle.
        # tests/test_cost_model.py asserts the two figures agree.
        round_trip = (2 * config["taker_fee_pct"] + config["expected_slippage_pct"]
                      + config["expected_funding_pct"])
        if value["buffer_pct"] < round_trip:
            raise ValueError("invalid config: ratchet buffer_pct %.4f is below the modelled "
                             "round-trip cost %.4f, which would make every stage-1 exit a net "
                             "loss" % (value["buffer_pct"], round_trip))
    # The entry standard and the per-grade risk caps. These were literal dicts inside
    # `risk_gate.evaluate()`, so the two knobs a strategy advisor would most want --
    # how far the target must sit, and how much risk each grade may take -- were the
    # only ones it could not reach. Bounds are wide but real: they must permit a
    # deliberate loosening (the measured problem is targets the market never reaches)
    # while refusing values that are nonsense rather than merely aggressive.
    for grade in ("strong", "medium", "weak"):
        for prefix, low, high in (("rr_min", 0.5, 10.0), ("risk_cap", 0.0001, 0.02)):
            key = "%s_%s" % (prefix, grade)
            if key not in config:
                continue                      # absent -> risk_gate's historical default
            value = config[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value) or not low <= value <= high:
                raise ValueError("invalid config: %s must be within %.4f..%.4f" % (key, low, high))
        # A per-grade risk cap above the hard ceiling is dead configuration: the gate
        # takes min(max_risk_pct, cap), so the cap could never bind. Reject it instead
        # of letting an advisor believe it raised the ceiling.
        cap = config.get("risk_cap_" + grade)
        if cap is not None and cap > config["max_risk_pct"]:
            raise ValueError("invalid config: risk_cap_%s (%.4f) exceeds max_risk_pct (%.4f)"
                             % (grade, cap, config["max_risk_pct"]))
    # The exit geometry the replay rig simulates. These were literals inside
    # `replay._candidate` while every one of them was reachable as policy - which made
    # the rig blind to the knobs it scored (see EVIDENCE_MODEL_VERSION 5). Bounds are
    # wide but real: a sub-ATR stop is inside ordinary noise, and a target beyond ~10R
    # is not a plan, it is a hope.
    for key, low, high in (("stop_atr_mult", 0.1, 5.0), ("tp1_r_mult", 0.5, 10.0),
                           ("tp2_r_mult", 0.5, 15.0)):
        if key not in config:
            continue                          # absent -> replay's historical default
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value) or not low <= value <= high:
            raise ValueError("invalid config: %s must be within %.4f..%.4f" % (key, low, high))
    # An inverted ladder makes tp2 unreachable by construction: `_advance_simulation`
    # tests tp2 before tp1, so tp2 < tp1 would silently collapse every exit to tp2.
    if config.get("tp2_r_mult") is not None and config.get("tp1_r_mult") is not None \
            and config["tp2_r_mult"] < config["tp1_r_mult"]:
        raise ValueError("invalid config: tp2_r_mult must be >= tp1_r_mult")
    if config["mode"] == "live" and os.environ.get("TRADING_ENABLE_LIVE") != "YES":
        raise ValueError("live mode also requires TRADING_ENABLE_LIVE=YES")
    return config


def load_config(root=ROOT):
    config = read_json(Path(root) / "state" / "config.json")
    mode_override = os.environ.get("TRADING_MODE")
    if mode_override:
        if mode_override not in ("demo", "live"):
            raise ValueError("TRADING_MODE must be demo or live")
        config["mode"] = mode_override
    return validate_config(config)
