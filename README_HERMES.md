# Hermes runbook

This repository is a risk-controlled workflow, not a standalone exchange client. Hermes must run the proposer and verifier as untrusted workers, then invoke `scripts/supervisor.py` for the deterministic promotion step. No model may call an order tool directly.

1. Install `requirements.txt`, set `TRADING_SYSTEM_ROOT` to this checkout, and leave `state/config.json` in `demo` mode.
2. After every `git pull`, run `python scripts/supervisor.py preflight` before restarting cron. Any change to `scripts/proposer_prompt.md`, `feature_version` or `state/config.json` changes the immutable strategy identity and **must** bump `state/config.json` `strategy_version` in the same commit; otherwise every Supervisor process fails at startup with `strategy version is immutable` and the cron chain stops (issue #19).
3. Run the proposer on its schedule. It writes an immutable v2 proposal with a market snapshot.
4. Run the verifier monitor every 15 seconds and review each pending proposal. The verifier writes an immutable pass or reject verdict.
5. Invoke `supervisor.py proposal.json verdict.json --current-price PRICE`. It validates the schema, hash, TTL, symbol allow-list and risk gate, then atomically creates `state/active_execution.json`.
6. The executor reconciles the claimed execution with OKX using client order IDs and reduce-only protection orders. Quantity must use OKX instrument metadata.
7. Run `python scripts/watchdog.py --run` as a separate process. It checks `health.json`, SQLite integrity/state, orphan exchange state, and the real exchange-native stop for every active position. Missing protection is checked again under `runtime.lock` before one reduce-only close is submitted, so an in-flight supervisor stop attachment wins the race. The supervisor refreshes `health.json` independently of the lock and active execution receives a bounded 2x heartbeat-age allowance. Configure `TRADING_ALERT_WEBHOOK_URL` for alerts and `TRADING_WATCHDOG_FAILURE_THRESHOLD` from 1 to 10 for transient heartbeat/transport grace.
8. Run `emergency_detector.py` as a compatibility cron if needed. It delegates to `supervisor tick`; protective closes are deterministic and do not require model dual-sign approval.
9. Run `python scripts/analytics.py` on a separate schedule. Its learning candidates are read-only recommendations and require backtest plus operator approval before any policy change.
10. For a registered canary version, run `python scripts/canary.py tick` after each snapshot scan and inspect `python scripts/canary.py status`. Canary positions are virtual, follow the replay/live partial and time-exit rules, and never call private OKX order APIs.

11. Advisory grid strategist (never live by itself): run `python scripts/grid_strategy.py wake` from a monitor-gated cron. Only on `wake: true` wake the model with `scripts/grid_strategist_prompt.md`, then submit its JSON with `grid_strategy.py ingest`. The overlay applies only when `state/grid.json` has `strategist_enabled: true`, and a real order still needs `grid.py open --confirm`.
12. Advisory strategy maker (never live by itself): run `python scripts/strategist.py wake` once a day. Only on `wake: true` wake the model with `scripts/strategist_prompt.md`, then `ingest` -> `review` -> `stage --version <v>` -> `replay` -> `strategy_registry.py score`; promotion stays operator-only.

For live deployment, set both `TRADING_MODE=live` and `TRADING_ENABLE_LIVE=YES` in the Hermes process environment; the tracked configuration remains `demo`. Keep API keys outside the repository.
