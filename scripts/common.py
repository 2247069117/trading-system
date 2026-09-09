"""Strict JSON, portable process locking and durable local state."""
import hashlib
import json
import math
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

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


@contextmanager
def state_lock(root=ROOT):
    """OS releases the advisory lock after a crash; never delete the lock file."""
    path = Path(root) / "state" / "runtime.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise StateLockBusy("runtime state lock is busy") from exc
        else:
            import fcntl
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise StateLockBusy("runtime state lock is busy") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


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
                "max_spread_pct", "slippage_pct", "taker_fee_pct", "funding_reserve_pct"):
        value = config[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 1:
            raise ValueError("invalid config: " + key)
    if config["max_risk_pct"] > 0.005 or not 1 <= config["max_leverage"] <= 3:
        raise ValueError("risk ceiling is 0.5% equity; leverage ceiling is 3")
    if config["max_margin_pct"] > 0.3 or config["daily_drawdown_pct"] > 0.03:
        raise ValueError("margin ceiling 30%; daily drawdown ceiling 3%")
    if not 30 <= config["proposal_ttl_seconds"] <= 900 or not 1 <= config["poll_seconds"] <= 30:
        raise ValueError("invalid TTL or poll interval")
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
