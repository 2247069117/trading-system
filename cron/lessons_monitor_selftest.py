"""lessons_monitor self-test: the gate must be constant when idle (zero token burn).

The failure this guards against: if the idle output varies over time (for example
because it includes "reviewed N minutes ago"), the cron monitor diff changes every
tick and the agent is woken every 30 minutes through the entire cooldown to do
nothing. Idle output must be byte-identical tick after tick.
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", "/opt/data/trading_system"))
sys.path.insert(0, str(ROOT / "scripts"))
from common import Store

MONITOR = Path(__file__).with_name("lessons_monitor.py")


def run_monitor(root):
    import os
    env = {**os.environ, "TRADING_SYSTEM_ROOT": str(root)}
    out = subprocess.run([sys.executable, str(MONITOR)], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def trade_result(store, key):
    store.put("trade_result", key, {"proposal_id": key, "symbol": "BTC-USDT-SWAP",
                                    "direction": "long", "net_pnl": 1.0,
                                    "exit_reason": "tp2", "estimated": False,
                                    "closed_at": "2026-09-14T00:00:00+00:00"}, immutable=True)


def main():
    failures = []

    # 1. No new settled trade -> constant idle output, repeated.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        store = Store(root)
        trade_result(store, "t1")
        store.put("settled_anchor_placeholder", "x", {"a": 1})
        # Simulate "already reviewed this book".
        store.put("lessons_run", "last", {"at_epoch": time.time(), "settled_trades": 1,
                                          "at": "2026-09-15T00:00:00+00:00"})
        store.close()
        first = run_monitor(root)
        time.sleep(1.1)
        second = run_monitor(root)
        print("idle #1:", first)
        print("idle #2:", second)
        if first != second:
            failures.append("idle output is not constant: %r vs %r" % (first, second))
        if first != "lessons:idle":
            failures.append("unexpected idle output: %r" % first)

    # 2. Cooldown branch (new trade but inside min_interval) must also be constant.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        store = Store(root)
        trade_result(store, "t1")
        trade_result(store, "t2")
        store.put("lessons_run", "last", {"at_epoch": time.time(), "settled_trades": 1,
                                          "at": "2026-09-15T00:00:00+00:00"})
        store.close()
        first = run_monitor(root)
        time.sleep(1.1)
        second = run_monitor(root)
        print("cooldown #1:", first)
        print("cooldown #2:", second)
        if first != second:
            failures.append("cooldown output is not constant: %r vs %r" % (first, second))

    # 3. A new settled trade past the cooldown -> wake line, and it carries a timestamp
    #    so it changes per minute (forcing the agent to run).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        store = Store(root)
        trade_result(store, "t1")
        store.put("lessons_run", "last", {"at_epoch": time.time() - 7 * 3600,
                                          "settled_trades": 0,
                                          "at": "2026-09-15T00:00:00+00:00"})
        store.close()
        hot = run_monitor(root)
        print("wake:", hot)
        if not hot.startswith("lessons_wake:"):
            failures.append("expected a wake line, got %r" % hot)

    # 4. Also prove lessons.peek itself leaves no state behind (a monitor must not
    #    consume the wake the agent needs).
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "state").mkdir()
        store = Store(root)
        trade_result(store, "t1")
        from lessons import peek, wake
        now = time.time()
        if not peek(store, now=now)["wake"]:
            failures.append("peek should report a wake for a fresh book")
        if not peek(store, now=now)["wake"]:
            failures.append("peek consumed the wake on its second call")
        if not wake(store, now=now)["wake"]:
            failures.append("wake did not fire after peeks")
        if peek(store, now=now)["wake"]:
            failures.append("wake did not consume the run")
        store.close()

    if failures:
        print("\nFAILED:")
        for line in failures:
            print(" -", line)
        return 1
    print("\nOK: monitor gate is constant when idle and read-only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
