#!/usr/bin/env python3
"""Hermes monitor for v2 proposals stored in state/runtime.sqlite3.

## Wake policy

**The agent wakes only when there is a pending proposal to review.**

The cron framework hashes this script's stdout byte-for-byte and compares it with the
hash stored at the last agent-triggering tick (`cron/monitor.py:check_monitor`): any byte
difference runs the agent, an identical output suppresses it. So the *shape of the token*
is the cost, and it has to be chosen deliberately.

The naive shape — `print("\\n".join(pending_ids))` — has one expensive edge. When the last
pending proposal leaves the list (reviewed, rejected, or reaped as `review_timeout`) the
output flips from `"<id>"` to `""`. That is a byte change, so the framework wakes the agent
to review nothing:

    2026-09-23 00:50:15  wake — real work: proposal 5fadb552 pending
    2026-09-23 00:54:15  engine reaps 5fadb552 as review_timeout (12th instance)
    2026-09-23 01:05:15  wake — nothing to review: output went "<id>" -> ""
                         cost: 936s, 28 API calls, ~1.9M input tokens, 3 ticks (01:10,
                         01:15, 01:20) swallowed by the in-flight lock, and the run
                         could only report "no pending"

So the token is **sticky on empty**: while at least one proposal is pending the token is
the sorted id list; when the list empties the monitor re-emits the last non-empty token
instead of falling back to `""`. Consequences:

    [A]        -> "A"            wake: real work
    []         -> "A" (sticky)   no wake: nothing to review
    [B]        -> "B"            wake: real work
    [A, B] -> [B] -> "B"         wake: B is still pending, work remains

The last row is deliberate. A *shrinking but non-empty* set still means unfinished work
(the agent may have run out of window mid-list), so it must wake. Only the transition to
**empty** carries no work at all — that is the one this script suppresses.

Sticky state lives in `$HERMES_HOME/state/verifier_monitor_state.json`, the same idiom
`grid_monitor.py` uses for its state/notify files (HERMES_HOME, not the trading root, so
the repo stays clean). It is deliberately not a second source of truth: the pending list
is still read from the store every tick, and the file only remembers what was last
announced.

## Failure behaviour

A crash is a monitor *source failure*, which the framework treats as "never a change" plus
an alert — i.e. a monitor that silently stops watching. So state-file I/O is best-effort
and can never raise; only a broken store propagates, because that is a real emergency and
the alert is the correct outcome.
"""
import json
import os
import sys
from pathlib import Path

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import Store  # noqa: E402

STATE_FILE = HERMES_HOME / "state" / "verifier_monitor_state.json"


def find_pending_proposals():
    store = Store(ROOT)
    try:
        return sorted(r["proposal"]["proposal_id"] for r in store.all("proposal") if r.get("state") == "pending")
    finally:
        store.close()


def _read_last_token():
    """Best-effort: an unreadable/absent state file means "nothing announced yet"."""
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("last_token")
        return value if isinstance(value, str) else ""
    except Exception:
        return ""


def _write_last_token(token):
    """Best-effort, atomic: a torn read would look like a change and wake the agent."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_token": token}), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def token():
    pending = find_pending_proposals()
    if not pending:
        return _read_last_token()
    value = "\n".join(pending)
    _write_last_token(value)
    return value


if __name__ == "__main__":
    print(token())
