# Hermes runbook

This repository is a risk-controlled workflow, not a standalone exchange client. Hermes must run the proposer and verifier as untrusted workers, then invoke `scripts/supervisor.py` for the deterministic promotion step. No model may call an order tool directly.

1. Install `requirements.txt`, set `TRADING_SYSTEM_ROOT` to this checkout, and leave `state/config.json` in `demo` mode.
2. Run the proposer on its schedule. It writes an immutable v2 proposal with a market snapshot.
3. Run the verifier monitor every 15 seconds and review each pending proposal. The verifier writes an immutable pass or reject verdict.
4. Invoke `supervisor.py proposal.json verdict.json --current-price PRICE`. It validates the schema, hash, TTL, symbol allow-list and risk gate, then atomically creates `state/active_execution.json`.
5. The executor reconciles the claimed execution with OKX using client order IDs and reduce-only protection orders. Quantity must use OKX instrument metadata.
6. Run `python scripts/watchdog.py --run` as a separate process. It checks `health.json`, SQLite integrity/state, and orphan exchange state. The supervisor refreshes `health.json` independently of `runtime.lock`; an active execution receives a bounded 2x heartbeat-age allowance. Configure `TRADING_ALERT_WEBHOOK_URL` for an external JSON alert sink. Heartbeat and exchange transport errors must repeat for 3 consecutive checks before a persistent halt is written; configure `TRADING_WATCHDOG_FAILURE_THRESHOLD` from 1 to 10 when a different grace period is required. The halt write does not acquire `runtime.lock`, a successful check resets its failure streak, and confirmed orphan state still halts immediately.
7. Run `emergency_detector.py` as a compatibility cron if needed. It delegates to `supervisor tick`; protective closes are deterministic and do not require model dual-sign approval.
8. Run `python scripts/analytics.py` on a separate schedule. Its learning candidates are read-only recommendations and require backtest plus operator approval before any policy change.
9. For a registered canary version, run `python scripts/canary.py tick` after each snapshot scan and inspect `python scripts/canary.py status`. Canary positions are virtual and never call private OKX order APIs.

Set `mode` to `live` only after paper-trading evidence, and set `TRADING_ENABLE_LIVE=YES` in the Hermes process environment. Keep API keys outside the repository.
