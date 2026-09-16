"""proposer_monitor self-test：静默 must be ONE constant, not one string per reason.

The failure this guards against (hit in production 2026-09-16): the monitor had two
incompatible ways of saying "do not wake the agent" — the active-position/halt branch
printed nothing, while the choppy branch printed `regime:choppy`. The cron scheduler
compares the monitor's stdout byte-for-byte and wakes the agent when it CHANGES, so
the moment a position closed during a choppy regime the output went `` -> `regime:choppy`
and the agent was woken for nothing:

    11:45:01  position closes (exchange_flat)
    11:45:52  monitor output changes -> agent woken
    12:00:56  agent finishes 23 API calls / 70k input tokens, proposal rejected

Every silent branch must therefore print the same token. The reason for silence may
change freely; its representation may not.
"""
import datetime
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", "/opt/data/trading_system"))
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store

MONITOR = Path(__file__).with_name("proposer_monitor.py")


def fresh():
    """A regime stamp that is fresh at the moment it is asked for.

    Hard-coding this date was the first version's bug: the constant aged past the
    monitor's 1-hour TTL and every "choppy" case came back as `regime_stale`.
    """
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def run_monitor(root):
    env = {**os.environ, "TRADING_SYSTEM_ROOT": str(root)}
    out = subprocess.run([sys.executable, str(MONITOR)], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout


def build(executions=(), halt=None, regime=None):
    """A throwaway trading root with exactly the state under test."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "state").mkdir()
    store = Store(root)
    for i, rec in enumerate(executions):
        store.put("execution", "exec%d" % i, rec)
    if halt:
        store.put("runtime", "halt", halt)
    if regime:
        store.put("regime", "latest", regime)
    store.close()
    return tmp, root


def main():
    failures = []

    # --- 1. every silent branch prints the SAME bytes -------------------------
    silent = {}
    with tempfile.TemporaryDirectory():
        cases = {
            "choppy": dict(regime={"label": "choppy", "created_at": fresh()}),
            "active_position+choppy": dict(
                executions=[{"state": "active", "symbol": "BTC-USDT-SWAP"}],
                regime={"label": "choppy", "created_at": fresh()}),
            "halt+choppy": dict(halt={"reason": "stale heartbeat"},
                                regime={"label": "choppy", "created_at": fresh()}),
            "active_position+trending": dict(
                executions=[{"state": "active", "symbol": "BTC-USDT-SWAP"}],
                regime={"label": "trending", "created_at": fresh()}),
        }
        for name, kwargs in cases.items():
            tmp, root = build(**kwargs)
            try:
                silent[name] = run_monitor(root)
            finally:
                tmp.cleanup()
            print("silent %-26s -> %r" % (name, silent[name]))

    distinct = set(silent.values())
    if len(distinct) != 1:
        failures.append("silent branches disagree on their representation: %r" % silent)
    if silent.get("choppy") != "proposer:idle\n":
        failures.append("expected the idle token, got %r" % silent.get("choppy"))

    # --- 2. the transition that actually cost tokens must be inert ------------
    # A position closing during choppy used to change the output; it must not now.
    with tempfile.TemporaryDirectory() as tmp1:
        root = Path(tmp1)
        (root / "state").mkdir()
        store = Store(root)
        store.put("execution", "exec0", {"state": "active", "symbol": "BTC-USDT-SWAP"})
        store.put("regime", "latest", {"label": "choppy", "created_at": fresh()})
        store.close()
        before = run_monitor(root)
        # the position settles -> only the execution record changes
        store = Store(root)
        store.put("execution", "exec0", {"state": "closed", "symbol": "BTC-USDT-SWAP"})
        store.close()
        after = run_monitor(root)
    print("\nclose-in-choppy: before=%r after=%r" % (before, after))
    if before != after:
        failures.append("closing a position during choppy changes the monitor output "
                        "(%r -> %r): the agent is woken for nothing" % (before, after))

    # --- 3. real wake branches still wake, and keep changing per minute -------
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        store = Store(root)
        store.put("regime", "latest", {"label": "trending", "created_at": fresh()})
        store.close()
        hot = run_monitor(root)
        print("trending ->", repr(hot))
        if not hot.startswith("scan_window:"):
            failures.append("trending must wake the proposer, got %r" % hot)
        if hot == "proposer:idle\n":
            failures.append("wake branch collapsed into the idle token")
        time.sleep(1.1)
        # A stale regime must also wake (scan cron may be down: let the agent heal).
        store = Store(root)
        store.put("regime", "latest",
                  {"label": "choppy", "created_at": "2020-01-01T00:00:00+00:00"})
        store.close()
        stale = run_monitor(root)
        print("stale    ->", repr(stale))
        if not stale.startswith("regime_stale:"):
            failures.append("a stale regime must wake the proposer, got %r" % stale)
        if stale == hot:
            failures.append("wake token must carry a minute stamp so each tick re-fires")

    # --- 4. a missing regime is a wake, not silence --------------------------
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        Store(root).close()
        missing = run_monitor(root)
        print("missing  ->", repr(missing))
        if not missing.startswith("regime_stale:"):
            failures.append("a missing regime must wake the proposer, got %r" % missing)

    if failures:
        print("\nFAILED:")
        for line in failures:
            print(" -", line)
        return 1
    print("\nOK: silence is one constant, the close-during-choppy transition is inert, "
          "and every wake branch still wakes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())