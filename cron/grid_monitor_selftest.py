#!/usr/bin/env python3
"""Scenario tests for the rev3 grid_monitor choppy-gap reminder."""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "gm", Path(__file__).with_name("grid_monitor.py"))
gm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gm)

tmp = Path(tempfile.mkdtemp(prefix="gmtest_"))
(tmp / "state").mkdir()
TT = tmp / "state" / "runtime.sqlite3"
con = sqlite3.connect(TT)
con.execute("CREATE TABLE objects (kind TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(kind,id))")
con.commit()
con.close()

gm.DB = TT
gm.STATE_FILE = tmp / "state" / "grid_monitor_state.json"
gm.NOTIFY_FILE = tmp / "state" / "grid_monitor_notified.json"
gm.ROOT = tmp

POLICY = {"enabled": True, "open_regimes": ["choppy"], "close_regimes": ["trending", "high_volatility"],
          "require_v2_flat": True, "min_equity_usdt": 50.0, "symbol": "BTC-USDT"}


def put(kind, key, payload):
    c = sqlite3.connect(TT)
    c.execute("INSERT OR REPLACE INTO objects VALUES (?,?,?)", (kind, key, json.dumps(payload)))
    c.commit()
    c.close()


def clear_objects():
    c = sqlite3.connect(TT)
    c.execute("DELETE FROM objects")
    c.commit()
    c.close()


def set_regime(label, age_s=5.0):
    at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age_s)
    put("regime", "latest", {"label": label, "created_at": at.isoformat()})


def write_policy(policy):
    (tmp / "state" / "grid.json").write_text(json.dumps(policy))


def reset_state():
    if gm.STATE_FILE.exists():
        gm.STATE_FILE.unlink()


def run():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = gm.main()
    return rc, buf.getvalue()


def no_pending():
    return {"pending": [], "records": []}


def with_pending():
    return {"pending": [{"algoId": "x1", "instId": "BTC-USDT", "floatProfit": "0", "gridProfit": "0"}],
            "records": []}


results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), "-", name, ("| " + detail if detail else ""))


write_policy(POLICY)
gm.grid_status = no_pending

# S1: choppy returns, no grid -> fires once, marks state
reset_state(); clear_objects()
set_regime("choppy")
rc, out = run()
st = json.loads(gm.STATE_FILE.read_text())
check("S1 fires on choppy gap", "震荡回归" in out and rc == 0, repr(out[:200]))
check("S1 state marked", st.get("reminded_episode") is True and bool(st.get("last_reminder_at")))

# S2: same episode, second tick -> silent
rc, out = run()
check("S2 silent on repeat tick", out == "", repr(out[:120]))

# S3: trending then choppy again within 4h cooldown -> silent
set_regime("trending"); run()
set_regime("choppy"); rc, out = run()
check("S3 cooldown blocks quick re-fire", out == "", repr(out[:160]))

# S3b: with cooldown disabled a fresh episode fires again
gm.REMIND_COOLDOWN_SECONDS = 0
set_regime("trending"); run()
set_regime("choppy"); rc, out = run()
check("S3b fresh episode fires (cooldown=0)", "震荡回归" in out, repr(out[:120]))
gm.REMIND_COOLDOWN_SECONDS = 4 * 3600

# S4: v2 execution open -> reminder blocked
reset_state(); clear_objects()
set_regime("trending"); run()
put("execution", "e1", {"state": "open"})
set_regime("choppy"); rc, out = run()
check("S4 v2 active blocks reminder", out == "", repr(out[:160]))

# S5: v2 halt set -> blocked
reset_state(); clear_objects()
put("runtime", "halt", {"reason": "test"})
set_regime("trending"); run()
set_regime("choppy"); rc, out = run()
check("S5 halt blocks reminder", out == "", repr(out[:160]))

# S6: grid pending -> no reminder
reset_state(); clear_objects()
set_regime("choppy")
gm.grid_status = with_pending
rc, out = run()
check("S6 pending grid -> no reminder", "震荡回归" not in out, repr(out[:160]))
gm.grid_status = no_pending

# S7: high_volatility -> silent
reset_state(); clear_objects()
set_regime("high_volatility")
rc, out = run()
check("S7 non-open regime silent", out == "", repr(out[:120]))

# S8: policy disabled -> silent
reset_state(); clear_objects()
write_policy({**POLICY, "enabled": False})
set_regime("choppy")
rc, out = run()
check("S8 disabled policy silent", out == "", repr(out[:120]))
write_policy(POLICY)

# S9: grid stops mid-episode while choppy persists -> fires (coverage lost)
reset_state(); clear_objects()
set_regime("trending"); run()
set_regime("choppy")
gm.grid_status = with_pending; run()
gm.grid_status = no_pending
rc, out = run()
check("S9 mid-episode grid loss fires", "震荡回归" in out, repr(out[:160]))

print()
fails = [r for r in results if not r[1]]
print("TOTAL: %d  PASS: %d  FAIL: %d" % (len(results), len(results) - len(fails), len(fails)))
sys.exit(1 if fails else 0)
