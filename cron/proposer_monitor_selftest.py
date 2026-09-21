"""proposer_monitor self-test：静默只有一个表示，唤醒跟着政策走。

## 守的是什么

**静默是一个常量，不是每种原因一个字符串。** 2026-09-16 事故：monitor 有两种写法
表达「不要唤醒」—— 「持仓中/halt」分支 print 空串，「choppy」分支 print("regime:" +
label)，两个字符串哈希不同。框架逐字节比较 stdout，于是**持仓在 choppy 期间平掉时，
输出从空串变成 "regime:choppy"，被读成「源发生了变化」→ 白唤醒一次 agent**：

    11:45:01 平仓（exchange_flat）
    11:45:52 monitor 输出变化 → 唤醒 agent
    12:00:56 agent 跑完 23 次 API / 70k input，提案当场被 review_gate 拒

所以每个静默分支必须印同一个 token；静默的**原因**可以随便变，**表示**不行。

**唤醒必须由「当前政策允许的候选」驱动，不能由硬编码的 regime 标签驱动。**
2026-09-21 baseline-20（AutoPromote 首次自主晋升：A/B 全 regime 熔断、只剩 C）之后，
旧规则（label in trending/high_volatility）和政策判断相反：15.53 天里有 519 个 choppy
tick 有政策允许的 C 候选却被静默（C 是唯一不被 choppy 伤到的模板），而 02:00 标签翻成
high_volatility 时它又醒了一次、agent 跑 2 分 13 秒发现零候选。本测试的正例/反例就是
这两条：**choppy 有 C 候选必须醒；同一个快照在政策熔断 C 之后必须不醒。**

用例 4/5 的意义：它们把**证据来源**钉死在政策入口上。如果以后有人把模板名单、
regime 标签或阈值复制进 monitor，这两条会立刻红，而不是等到实盘少做单才发现闸门和
政策又分家了。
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
from common import Store  # noqa: E402

MONITOR = Path(__file__).with_name("proposer_monitor.py")
IDLE = "proposer:idle\n"
FAILURES = []


def check(condition, message):
    print(("  ok   " if condition else "  FAIL ") + message)
    if not condition:
        FAILURES.append(message)
    return condition


def now_iso(age_seconds=0.0):
    """现场生成时间戳：写死日期会随时间滑出 TTL，让用例因为错的原因通过。"""
    return (datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(seconds=-age_seconds)).isoformat()


def run_monitor(root):
    env = {**os.environ, "TRADING_SYSTEM_ROOT": str(root), "TRADING_ENABLE_LIVE": "YES"}
    out = subprocess.run([sys.executable, str(MONITOR)], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout


def features(**overrides):
    """一套「哪个模板都不触发」的特征（全部 weak/none），再按用例覆盖。"""
    value = dict(rsi_1h=50.0, rsi_4h=50.0, macd_dif=0.0, macd_dea=0.0,
                 high_24h=110.0, low_24h=90.0, high_7d=110.0, low_7d=90.0,
                 closed_1h=100.0, closed_4h=100.0, volume_4h_ratio=1.0,
                 lower_wick_ratio=1.0, upper_wick_ratio=1.0, atr=1.0, atr_p95=2.0)
    value.update(overrides)
    return value


def snapshot(symbol, price=100.0, age=0.0, **overrides):
    return {"snapshot_id": "s-%s-%s" % (symbol, age), "created_at": now_iso(age),
            "symbol": symbol, "price": price, "features": features(**overrides)}


C_SHORT = dict(rsi_1h=75.0, high_7d=100.0, upper_wick_ratio=2.0)   # C 空 = strong @ 99.5
C_SHORT_PRICE = 99.5
C_SHORT_WEAK = dict(rsi_1h=75.0, high_7d=120.0, upper_wick_ratio=1.0)  # 只中一条 -> weak
A_LONG_ONLY = dict(rsi_1h=35.0, low_7d=95.0, lower_wick_ratio=2.0,
                   macd_dif=0.5, macd_dea=0.3)                     # A 多 = strong，C 只 weak


def regime_record(label, disabled=("A", "B"), state="assessed", age=0.0):
    """gate_view 真正读的记录；state 不是 assessed 时一律走 neutral 回退。"""
    return {"state": state, "label": label, "created_at": now_iso(age),
            "risk_multiplier": 0.75, "disabled_conditions": list(disabled)}


def build(regime=None, executions=(), halt=None, snapshots=(), config=None):
    """一个只含被测状态的临时 trading root。"""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "state").mkdir()
    if config is not None:
        (root / "state" / "config.json").write_text(config)
    store = Store(root)
    for i, rec in enumerate(executions):
        store.put("execution", "exec%d" % i, rec)
    if halt:
        store.put("runtime", "halt", halt)
    if regime:
        store.put("regime", "latest", regime)
    for i, value in enumerate(snapshots):
        store.put("snapshot", "%s-%d" % (value["snapshot_id"], i), value, immutable=True)
    store.close()
    return tmp, root


def monitor_once(**kwargs):
    tmp, root = build(**kwargs)
    try:
        return run_monitor(root)
    finally:
        tmp.cleanup()


# --- 1. 每个静默分支印同一串字节 -----------------------------------------------
print("1. silent branches must share one representation")
for name, out in {
    "no candidates (choppy)": monitor_once(regime=regime_record("choppy")),
    "no candidates (trending)": monitor_once(regime=regime_record("trending")),
    "position + choppy": monitor_once(
        regime=regime_record("choppy"),
        executions=[{"state": "active", "symbol": "BTC-USDT-SWAP"}]),
    "position + live candidate": monitor_once(
        regime=regime_record("choppy"),
        executions=[{"state": "active", "symbol": "BTC-USDT-SWAP"}],
        snapshots=[snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, **C_SHORT)]),
    "halt + choppy": monitor_once(
        regime=regime_record("choppy"), halt={"reason": "stale heartbeat"}),
}.items():
    check(out == IDLE, "%-26s -> %r" % (name, out))

# --- 2. 真正花过 token 的那次转变必须无感 -------------------------------------
print("\n2. closing a position must not change the output")
tmp, root = build(regime=regime_record("choppy"),
                  executions=[{"state": "active", "symbol": "BTC-USDT-SWAP"}])
try:
    before = run_monitor(root)
    store = Store(root)
    store.put("execution", "exec0", {"state": "closed", "symbol": "BTC-USDT-SWAP"})
    store.close()
    after = run_monitor(root)
finally:
    tmp.cleanup()
check(before == after, "close-in-choppy inert: %r -> %r" % (before, after))

# --- 3. 修的正是这个：choppy 里政策允许的候选必须唤醒 --------------------------
print("\n3. the regression being fixed: an allowed candidate in choppy wakes")
choppy_c = monitor_once(regime=regime_record("choppy"),
                        snapshots=[snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, **C_SHORT)])
check(choppy_c.startswith("scan_window:"), "choppy + C candidate -> %r" % choppy_c)
check("BTC-USDT-SWAP|short|C" in choppy_c, "token names the candidate -> %r" % choppy_c)

# --- 4. 同一快照，政策熔断 C 之后必须静默（证据来自政策入口，不是硬编码）-------
print("\n4. the same snapshot must go silent once the policy bans C")
banned_c = monitor_once(regime=regime_record("choppy", disabled=("A", "B", "C")),
                        snapshots=[snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, **C_SHORT)])
check(banned_c == IDLE, "same candidate, C banned by policy -> %r" % banned_c)

# --- 5. 被熔断的模板不唤醒（A 强、C 弱）--------------------------------------
print("\n5. a banned template's signal must not wake")
check(monitor_once(regime=regime_record("choppy"),
                   snapshots=[snapshot("ETH-USDT-SWAP", 100.0, **A_LONG_ONLY)]) == IDLE,
      "A-only signal while A is banned -> idle")

# --- 6. allow_weak_signals 被真的读进来 --------------------------------------
print("\n6. weak signals follow config['allow_weak_signals']")
weak = [snapshot("SOL-USDT-SWAP", 100.0, **C_SHORT_WEAK)]
check(monitor_once(regime=regime_record("choppy"), snapshots=weak) == IDLE,
      "weak C, allow_weak_signals absent -> idle")
check(monitor_once(regime=regime_record("choppy"), snapshots=weak,
                   config='{"allow_weak_signals": true}').startswith("scan_window:"),
      "weak C, allow_weak_signals=true -> wake")

# --- 7. token 不随时间变；出现新候选才变 -------------------------------------
print("\n7. the token is stable in time and changes only on a new candidate")
tmp, root = build(regime=regime_record("choppy"),
                  snapshots=[snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, **C_SHORT)])
try:
    first = run_monitor(root)
    time.sleep(1.1)
    second = run_monitor(root)
finally:
    tmp.cleanup()
check(first == second, "no per-minute stamp in the wake token: %r == %r" % (first, second))
check(monitor_once(regime=regime_record("choppy"), snapshots=[
    snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, **C_SHORT),
    snapshot("ETH-USDT-SWAP", C_SHORT_PRICE, **C_SHORT)]) != first,
    "a second candidate changes the token")

# --- 8. 窗口按时间算：2 小时前的候选算数，10 小时前的不算 ---------------------
print("\n8. the 8h window is time-based")
check(monitor_once(regime=regime_record("choppy"), snapshots=[
    snapshot("BTC-USDT-SWAP", 100.0),
    snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, age=2 * 3600, **C_SHORT)]).startswith("scan_window:"),
    "candidate 2h ago (inside the window) -> wake")
check(monitor_once(regime=regime_record("choppy"), snapshots=[
    snapshot("BTC-USDT-SWAP", 100.0),
    snapshot("BTC-USDT-SWAP", C_SHORT_PRICE, age=10 * 3600, **C_SHORT)]) == IDLE,
    "candidate 10h ago (aged out) -> idle")

# --- 9. regime 缺失/过期 -> 保守唤醒，且每条 tick 重试 ------------------------
print("\n9. a missing or stale regime keeps waking (self-heal)")
stale_a = monitor_once(regime=regime_record("choppy", age=7200))
minute = int(time.time() // 60)
check(stale_a.startswith("regime_stale:"), "stale regime -> %r" % stale_a)
# 断言 token 的「形状」而不是跟时钟赛跑：它带当前分钟戳，所以下一分钟必然变字节
# （框架逐字节比 stdout，变了就重试），这里不必真的 sleep 到下一分钟。
check(stale_a == "regime_stale:%d\n" % minute, "stale token carries the current minute")
check("regime_stale:%d\n" % (minute + 1) != stale_a, "the stale token changes next minute")
check(monitor_once().startswith("regime_stale:"), "missing regime -> wake")

# --- 10. 有快照但一条信号都算不出来 -> 保守唤醒，不许静默成「没机会」---------
print("\n10. unreadable snapshots must not read as 'no opportunity'")
check(monitor_once(regime=regime_record("choppy"), snapshots=[
    {"snapshot_id": "broken", "created_at": now_iso(), "symbol": "BTC-USDT-SWAP",
     "price": 100.0}]).startswith("regime_stale:"),
    "a snapshot with no features -> conservative wake")

if FAILURES:
    print("\nFAILED (%d):" % len(FAILURES))
    for line in FAILURES:
        print(" -", line)
    raise SystemExit(1)
print("\nOK: silence is one constant, the gate follows the live policy, and the window is "
      "time-based")
