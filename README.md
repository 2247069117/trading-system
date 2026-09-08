# Hermes trading system v2

This is a fail-closed proposal, review and execution workflow for OKX USDT linear swaps. Models are untrusted workers: they produce proposal or verdict JSON, while deterministic Python code validates, approves, sizes and reconciles orders.

The default is `demo`. Live trading additionally requires `TRADING_ENABLE_LIVE=YES` and explicit `mode: live` in `state/config.json`. Keep credentials in the Hermes environment using `OKX_DEMO_API_KEY`, `OKX_DEMO_SECRET_KEY`, `OKX_DEMO_PASSPHRASE` (or the `OKX_LIVE_*` equivalents). Nothing in this repository contains credentials.

## Flow

1. `python scripts/supervisor.py scan` seals symbol-specific market snapshots after filtering the allow-list by quote volume and spread.
2. Hermes proposer reads a snapshot and writes one v2 proposal JSON into `proposals/`; `supervisor ingest` imports it into SQLite exactly once.
3. `scripts/verifier_monitor.py` reads SQLite and wakes Hermes for pending IDs. The verifier calls `review <proposal_id>`, independently fetches data, then writes a v2 verdict. A pass is accepted only with the original SHA-256 hash and review ID.
4. `python scripts/supervisor.py verdict verdict.json` promotes a valid pass to `approved`; `tick` atomically claims the single execution slot and starts the deterministic executor.
5. `python scripts/supervisor.py run` continuously reconciles OKX by client order ID, maintains reduce-only stops, handles partial fills/time stops, and records append-only events in `state/runtime.sqlite3`. Its process heartbeat is refreshed independently of the serialized trading tick. Run `python scripts/watchdog.py --run` as a separate Hermes process; it checks heartbeat age, SQLite-backed execution state and exchange orphan state. Transient heartbeat and transport failures halt after 3 consecutive checks by default; set `TRADING_WATCHDOG_FAILURE_THRESHOLD` to an integer from 1 to 10 to adjust this. Heartbeat age gets a bounded 2x grace period while an execution is active, and the watchdog can persist a halt without acquiring the trading lock. Confirmed orphan state still halts immediately.

Each tick first checks for orphan positions, pending orders or algo orders. A closed execution is settled from OKX fills and funding bills; the ledger records gross/net PnL, fees, funding, MFE, MAE, exit reason and strategy hash. If fills are temporarily unavailable, settlement remains pending and is retried on a later tick without reopening the position.

No model may place, cancel or modify an order. Emergency closes are deterministic reduce-only closes; model dual-sign approval is not used for a protective action. `scripts/emergency_detector.py` is a compatibility wrapper that delegates to `supervisor tick`; it does not require an `okx` CLI.

Run `python scripts/analytics.py` periodically to produce a read-only performance report. It reports expectancy, profit factor, MFE/MAE and exit reasons, and may emit candidates after at least 20 trades in a group. Every candidate is advisory and includes `policy_change_required: true`; no Agent or report can change live policy.

Run `python scripts/replay.py --strategy-version challenger-1` to replay sealed snapshots offline. Replay writes only `shadow_result` records and never calls private OKX APIs or changes live execution state. Compare its report with the current `trade_result` groups before proposing a policy change.

Register and inspect versions with `python scripts/strategy_registry.py list` and score a challenger with `python scripts/strategy_registry.py score --strategy-id baseline --version challenger-1`. Promotion is a separate operator action (`shadow -> canary -> active`), requires the deterministic score gate, and never happens from an Agent report.

For a new version, first register its immutable hashes with `strategy_registry.py register`, run `replay.py`, score it, then promote to canary. Only after canary validation may an operator promote it to active; retire the old active version first. These commands update SQLite status and append an audit event.

Run `python scripts/canary.py tick` after each snapshot scan. A registered `canary` strategy receives shadow positions using the same signal, ATR stop and TP1 rules, but no exchange orders. Inspect `python scripts/canary.py status`; canary results are separate from live `trade_result` records and every promotion still requires an operator action.

## Contracts and tests

- `scripts/schema.py`: JSON Schema v2 and direction-aware R:R.
- `scripts/risk_gate.py`: fail-closed risk, fee/funding reserve, tick/lot/contract sizing.
- The configured `symbols` list is a candidate pool. Each scan dynamically removes contracts whose exchange minimum order exceeds the current `max_notional_pct` equity cap; the risk ceiling and allow-list rules remain unchanged.
- `scripts/okx.py`: REST adapter with demo/live credential separation and unknown-write-result handling.
- `scripts/market.py`: confirmed-candle validation, ATR percentile, RSI/MACD and signal evidence.
- `scripts/supervisor.py`: inbox quarantine, TTLs, immutable hashes, review state machine and approval boundary.
- `scripts/executor.py`: idempotent order reconciliation and circuit breakers.

Run `python -m unittest discover -s tests -v` before deployment. Start with paper trading and verify fills, stops, partial fills, restarts, API outages and daily drawdown handling before changing to live mode.
