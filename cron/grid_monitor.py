#!/usr/bin/env python3
"""Grid pilot monitor: auto-stop on close regime, periodic PnL report, silent otherwise.

Design (2026-09-11, rev3; initial 2026-09-10 rev2):
- Reads local sqlite (objects kind=grid / regime/latest) with stdlib only, so the
  cron scheduler's system python can run it without repo deps.
- Source of truth for "grid is running" is the EXCHANGE (grid.py status pending),
  never the local record alone: repo `sync()` only ever moves records toward
  `running` and `stop_grid()`/`stop()` never converge the local record to a
  terminal state, so local records stay `running` forever after a stop.
- Auto-stop: when the exchange reports a pending grid and the regime is fresh
  with a label in CLOSE_REGIMES, execute `grid.py stop --confirm`. Protective
  close, no operator confirmation (same philosophy as v2 emergency exit).
- Event dedup: one notification per event signature, persisted in NOTIFY_FILE,
  so a stopped grid is reported once instead of on every 5-minute tick.
- PnL report: only inside the first 5 minutes of UTC hours that are multiples of
  REPORT_EVERY_HOURS (0/6/12/18), i.e. 4 reports/day, not 12/hour.
- Choppy-gap reminder (rev3): the grid only auto-stops, nothing re-opens it, so a
  choppy stretch can pass with zero coverage (2026-09-10/11: 23 hours). When a
  fresh `open_regimes` label is active and no grid is running while the open gate's
  v2-side preconditions hold, send one reminder per choppy episode (4h cooldown).
  Opening stays an operator decision - this only notifies, never opens.
- Everything else: empty stdout (no delivery, zero tokens).
"""
import datetime
import json
import os
import subprocess
import sys
import sqlite3
from pathlib import Path

# Portable: TRADING_SYSTEM_ROOT wins, then HERMES_HOME/trading_system, then the
# historical default. A new deployment only needs the env var set once.
HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
ROOT = Path(os.environ.get("TRADING_SYSTEM_ROOT", HERMES_HOME / "trading_system"))
ENV_FILE = Path(os.environ.get("HERMES_ENV_FILE", HERMES_HOME / ".env"))
VENV_PY = ROOT / ".venv" / "bin" / "python"
DB = ROOT / "state" / "runtime.sqlite3"
NOTIFY_FILE = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "state" / "grid_monitor_notified.json"
REPORT_EVERY_HOURS = 6
REPORT_WINDOW_MIN = 5
ALERT_LOSS_USDT = 8.0  # 25U pilot, alert at -32%
CLOSE_REGIMES = ("trending", "high_volatility")
LIVE_STATES = ("running", "requested", "unknown")
REMIND_COOLDOWN_SECONDS = 4 * 3600  # at most one choppy-gap reminder per 4h
STATE_FILE = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "state" / "grid_monitor_state.json"


def read_env(key):
    if not ENV_FILE.exists():
        return None
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def db_rows(kind, key=None):
    if not DB.exists():
        return []
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        if key is None:
            rows = con.execute(
                "SELECT id, payload FROM objects WHERE kind=?", (kind,)).fetchall()
        else:
            rows = con.execute(
                "SELECT id, payload FROM objects WHERE kind=? AND id=?", (kind, key)).fetchall()
        return [(r[0], json.loads(r[1])) for r in rows]
    finally:
        con.close()


def load_grid_policy():
    path = ROOT / "state" / "grid.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def regime_state():
    rows = db_rows("regime", "latest")
    if not rows:
        return None, False
    _, r = rows[0]
    try:
        at = datetime.datetime.fromisoformat(r.get("created_at", ""))
        age = datetime.datetime.now(datetime.timezone.utc) - at
        fresh = age.total_seconds() <= 3600  # regime.json ttl_seconds
    except (ValueError, TypeError):
        fresh = False
    return r.get("label"), fresh


def local_grids():
    """Local records that claim to be live (may be stale; see module docstring)."""
    return [rec for _, rec in db_rows("grid") if rec.get("state") in LIVE_STATES]


def python_for_repo():
    """The interpreter used to invoke repo scripts.

    Prefer the checkout's venv (it carries `requirements.txt`), but fall back to
    the running interpreter so a new deployment that installed the dependency
    globally is not reported as a monitoring failure.
    """
    if VENV_PY.exists():
        return str(VENV_PY)
    return sys.executable


def run_grid(argv, timeout=90):
    env = os.environ.copy()
    live = read_env("TRADING_GRID_ENABLE_LIVE")
    if live:
        env["TRADING_GRID_ENABLE_LIVE"] = live
    env.setdefault("TRADING_SYSTEM_ROOT", str(ROOT))
    return subprocess.run(
        [python_for_repo(), str(ROOT / "scripts" / "grid.py"), *argv],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)


def exchange_grids():
    """Pending grids on the exchange = source of truth. None means "unknown"."""
    result = run_grid(["status"], timeout=60)
    try:
        return json.loads(result.stdout).get("pending") or []
    except ValueError:
        return None


def grid_status():
    """Full parsed `grid.py status`, or None when unparseable."""
    result = run_grid(["status"], timeout=60)
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def seen(key):
    """True if this event signature was already notified (persisted across ticks)."""
    try:
        data = json.loads(NOTIFY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return bool(data.get(key))


def mark(key):
    try:
        data = json.loads(NOTIFY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[key] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    NOTIFY_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOTIFY_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def notify_once(key, text):
    if seen(key):
        return None
    mark(key)
    return text


def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(data):
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass  # best effort; never crash the tick for bookkeeping


def v2_blocked(policy):
    """v2-side preconditions grid.py's open gate checks before an order."""
    if not policy.get("require_v2_flat"):
        return False
    if [rec for _, rec in db_rows("execution") if rec.get("state") != "closed"]:
        return True
    return bool(db_rows("runtime", "halt"))


def choppy_reopen_reminder(label, fresh, policy, state, now):
    """Remind (at most once per choppy episode) that the grid is not running.

    The monitor only auto-stops grids; nothing re-opens them, so without this a
    whole choppy stretch can pass uncovered (2026-09-10/11: 23 hours). Opening
    stays an operator decision - this only notifies.
    """
    if not policy.get("enabled"):
        return None
    if label not in (policy.get("open_regimes") or ["choppy"]) or not fresh:
        return None
    if state.get("reminded_episode"):
        return None
    if v2_blocked(policy):
        return None
    last = state.get("last_reminder_at")
    if last:
        try:
            age = (now - datetime.datetime.fromisoformat(last)).total_seconds()
            if 0 <= age < REMIND_COOLDOWN_SECONDS:
                return None
        except (ValueError, TypeError):
            pass
    lines = ["🌊 震荡回归，但网格没在跑",
             "· regime=%s（数据新鲜）· 交易所无网格" % label]
    if policy.get("require_v2_flat"):
        lines.append("· v2 空仓 / 无 halt（开网格前置条件满足）")
    lines.append("· 要重开吗？回复「开网格」我来处理（BTC-USDT · 25U · 20 格 · ±8% · 带 SL）")
    lines.append("· （此提醒每轮震荡最多一次）")
    return "\n".join(lines)


def sig(prefix, items):
    ids = sorted(str(i.get("algo_id") or i.get("id") or i.get("algoId") or "?") for i in items)
    return "%s:%s" % (prefix, ",".join(ids))


def stop_grids(regime_label, pending):
    """Protective stop. Reports only when a stop actually happened."""
    out = []
    for row in pending:
        algo_id = row.get("algoId")
        argv = ["stop", "--confirm"]
        if algo_id:
            argv += ["--algo-id", str(algo_id)]
        result = run_grid(argv)
        if result.returncode != 0:
            out.append("⚠️ 网格停止失败（regime=%s, algo=%s）exit=%d: %s"
                       % (regime_label, algo_id, result.returncode, result.stderr.strip()[:300]))
            continue
        try:
            parsed = json.loads(result.stdout)
        except ValueError:
            out.append("⚠️ 网格停止输出无法解析（algo=%s）: %s" % (algo_id, result.stdout.strip()[:200]))
            continue
        if parsed.get("action") == "stopped":
            stopped = parsed.get("stopped") or []
            for item in stopped:
                out.append("🛑 网格已自动停止（regime=%s）algo=%s state=%s"
                           % (regime_label, item.get("algo_id", algo_id), item.get("state")))
            if not stopped:
                out.append("🛑 网格已自动停止（regime=%s）algo=%s" % (regime_label, algo_id))
        elif parsed.get("action") in ("hold", "refused"):
            # Nothing to stop (already gone). Silent: no repeat notification.
            continue
        else:
            out.append("⚠️ 网格停止返回未知动作 algo=%s: %s" % (algo_id, json.dumps(parsed)[:200]))
    return "\n".join(out) if out else None


def pnl_report(data):
    pending = (data or {}).get("pending") or []
    records = (data or {}).get("records") or []
    if not pending:
        return None  # nothing running: no periodic PnL report at all
    lines = ["📊 网格盈亏（%s UTC）" % datetime.datetime.now(datetime.timezone.utc).strftime("%m-%d %H:%M")]
    for g in pending:
        inst = g.get("instId")
        invest = g.get("investment", "?")
        float_pnl = float(g.get("floatProfit") or 0)
        grid_pnl = float(g.get("gridProfit") or 0)
        ratio = g.get("pnlRatio") or "?"
        lines.append("· %s | 投入 %sU | 网格利润 %+.4fU | 浮动 %+.4fU | 合计 %+.4fU | 收益率 %s"
                     % (inst, invest, grid_pnl, float_pnl, grid_pnl + float_pnl, ratio))
        if g.get("maxPx") and g.get("minPx"):
            lines.append("· 区间 %s ~ %s | 格数 %s" % (g["minPx"], g["maxPx"], g.get("gridNum")))
    for r in records:
        if r.get("state") in LIVE_STATES:
            lines.append("· 本地记录 %s: state=%s%s" % (r.get("symbol", "?"), r.get("state"),
                                                       "（algo_id=%s）" % r.get("algo_id") if r.get("algo_id") else ""))
    return "\n".join(lines)


def main():
    now = datetime.datetime.now(datetime.timezone.utc)
    label, fresh = regime_state()
    local = local_grids()
    data = grid_status()

    if data is None:
        # Exchange unreachable: never stop blindly, stay silent, retry next tick.
        return 0

    pending = data.get("pending") or []
    policy = load_grid_policy()
    state = load_state()
    state_dirty = False
    if label != state.get("label"):
        # New regime episode: a choppy gap gets at most one fresh reminder.
        state["label"] = label
        state["reminded_episode"] = False
        state_dirty = True

    reminder = None
    if not pending and not local:
        reminder = choppy_reopen_reminder(label, fresh, policy, state, now)
    if reminder:
        state["reminded_episode"] = True
        state["last_reminder_at"] = now.isoformat()
        state_dirty = True
    if state_dirty:
        save_state(state)

    if pending:
        # 1) protective auto-stop when the regime turned bad
        if label in CLOSE_REGIMES and fresh:
            msg = stop_grids(label, pending)
            if msg:
                print(msg)
            return 0
        # 2) regime turned bad but the record is stale: warn once, do not stop blind
        if label in CLOSE_REGIMES and not fresh:
            msg = notify_once(sig("stale_regime", pending),
                              "⚠️ 网格运行中且 regime=%s（数据已过期 >1h），自动停已推迟：先刷新 regime 再停" % label)
            if msg:
                print(msg)
            return 0
        # 3) floating-loss alert, once per signature
        for g in pending:
            total = float(g.get("floatProfit") or 0) + float(g.get("gridProfit") or 0)
            if total <= -ALERT_LOSS_USDT:
                msg = notify_once("loss:%s" % g.get("algoId"),
                                  "🔴 网格浮亏告警：%s 合计 %+.2fU（超 -%.1fU）"
                                  % (g.get("instId"), total, ALERT_LOSS_USDT))
                if msg:
                    print(msg)
                return 0
    elif local:
        # Exchange has no pending grid but a local record still says live:
        # the grid ended (protective stop, manual stop, or fill-out). Report once.
        msg = notify_once(sig("ended", local),
                          "🛑 网格已不在交易所运行（本地记录仍为 %s）\n"
                          "· 请用 grid.py status 核对最终盈亏；本地记录收敛缺陷见 issue"
                          % ",".join(sorted({r.get("state", "?") for r in local})))
        if msg:
            print(msg)
        return 0

    else:
        # 4) choppy came back but no grid is running -> remind once per episode
        if reminder:
            print(reminder)
            return 0

    # 5) periodic PnL report: 4x/day (0/6/12/18 UTC + first 5 minutes only)
    if now.hour % REPORT_EVERY_HOURS == 0 and now.minute < REPORT_WINDOW_MIN:
        report = pnl_report(data)
        if report:
            print(report)
    # else: silent, empty stdout -> no delivery, no agent wake
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # never crash the cron silently
        print("⚠️ 网格监控脚本异常: %s" % str(exc)[:300])
        raise SystemExit(0)
