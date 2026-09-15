# Hermes trading system v2

A fail-closed proposal, review and execution workflow for OKX USDT linear swaps. Models are
untrusted workers: they produce proposal or verdict JSON, while deterministic Python code
validates, approves, sizes and reconciles orders.

**Model choice is entirely yours.** Nothing in this repository is bound to a specific vendor or
model name — the workers only need to read a prompt file, run a CLI, and write one JSON object.
Use a cheap fast model for the proposer and executors and a stronger reasoning model for the
verifier if you like, or a single model for all of them; the deterministic layer enforces the
same contract either way. See `README_HERMES.md` for the full deployment runbook, including the
complete list of cron jobs to create.

The tracked default is `demo`. A live deployment must set both `TRADING_MODE=live` and `TRADING_ENABLE_LIVE=YES` (or maintain an explicit deployment-only `mode: live` configuration). Keep credentials in the Hermes environment using `OKX_DEMO_API_KEY`, `OKX_DEMO_SECRET_KEY`, `OKX_DEMO_PASSPHRASE` (or the `OKX_LIVE_*` equivalents). Nothing in this repository contains credentials.

## Flow

1. `python scripts/supervisor.py scan` seals symbol-specific market snapshots after filtering the allow-list by quote volume and spread.
2. Hermes proposer reads a snapshot and writes one v2 proposal JSON into `proposals/`; `supervisor ingest` imports it into SQLite exactly once.
3. `scripts/verifier_monitor.py` reads SQLite and wakes Hermes for pending IDs. The verifier calls `review <proposal_id>`, independently fetches data, then writes a v2 verdict. A pass is accepted only with the original SHA-256 hash and review ID.
4. `python scripts/supervisor.py verdict verdict.json` promotes a valid pass to `approved`; `tick` atomically claims the single execution slot and starts the deterministic executor.
5. `python scripts/supervisor.py run` continuously reconciles OKX by client order ID, maintains reduce-only stops, handles partial fills/time stops, and records append-only events in `state/runtime.sqlite3`. Its process heartbeat is refreshed independently of the serialized trading tick. Run `python scripts/watchdog.py --run` as a separate Hermes process; it checks heartbeat age, SQLite-backed execution state, exchange orphan state, and the actual exchange-native stop protecting an active position. If protection is missing, the watchdog acquires the trading lock, checks again, then submits one deterministic reduce-only close. Transport failures halt after 3 consecutive checks by default; set `TRADING_WATCHDOG_FAILURE_THRESHOLD` to an integer from 1 to 10 to adjust this.

  Heartbeat policy (issue #14): the base age limit is 180 seconds (`TRADING_WATCHDOG_MAX_AGE_SECONDS`, 30-3600), which covers the observed 110-120 second Hermes cron scheduling latency, and it is doubled while a position is exposed. With no active position a late heartbeat has no protection object, so the watchdog records the failure and alerts but does **not** halt; when the heartbeat is fresh again, the account is flat and reconciliation is clean, a halt whose reason is exactly `missing heartbeat` or `stale or failed heartbeat` is cleared automatically and recorded as `halt_auto_cleared`. Every other halt still requires an operator (`python scripts/supervisor.py clear`). Confirmed orphan or unprotected state still fails closed.

Each tick first checks for orphan positions, pending orders or algo orders. A closed execution is settled from OKX fills and funding bills; the immutable ledger is written only after both entry fills and the full matching exit quantity are present. Missing entry or exit fills remain pending and are retried without reopening the position. Fills are matched first by stored client/order IDs; if that is incomplete, the dedicated single-position account allows a second pass over fills of that symbol inside the execution window, which covers exchange-native stop triggers and closes whose client ID was never persisted (the `exchange_flat` branch of issue #17).

Settlement gaps are no longer silent: when a closed execution still has no ledger entry after `TRADING_SETTLEMENT_GAP_SECONDS` (default 3600), the engine emits a `settlement_gap` alert plus an audit event and writes a clearly flagged fallback result (`settlement_status: estimated_equity_delta`, `estimated: true`) from the flat account's equity delta, so analytics keeps a complete sample. Estimated rows are counted separately (`estimated_trades`) and never become parameter candidates, which still require at least 20 fill-backed trades.

No model may place, cancel or modify an order. Emergency closes are deterministic reduce-only closes; model dual-sign approval is not used for a protective action. `scripts/emergency_detector.py` is a compatibility wrapper that delegates to `supervisor tick`; it does not require an `okx` CLI.

A symbol whose most recent close was a protective stop is blocked from re-entry for `stop_out_cooldown_seconds` (default 14400, 0 disables). Stop-outs are classified from evidence, not from one exit reason: the executor writes `stop_loss` only for its own soft stop, while an exchange-native trigger closes the execution as `exchange_flat` with no strategy-issued close order, which is the path both real stop-outs here took. Strategy closes, the fail-closed `unprotected` close and the `emergency` kill switch are not stop-outs (see `README_HERMES.md` step 15).

Run `python scripts/analytics.py` periodically to produce a read-only performance report. It reports expectancy, profit factor, MFE/MAE and exit reasons, and may emit candidates after at least 20 trades in a group. Every candidate is advisory and includes `policy_change_required: true`; no Agent or report can change live policy.

A deterministic profit ratchet exists as an **offline measurement rig**, not as live behaviour: `scripts/ratchet.py` holds the ladder arithmetic as pure functions and `replay.py` measures rules built on it against sealed snapshots. It was implemented in the executor, measured, and reverted — on honest fills no setting beats the baseline, and a tightening stop sells the payoff tail that pays in a low-win-rate/high-R-target book (README_HERMES.md item 16). The key `profit_ratchet` remains in the configuration surface and is **off unless a policy sets it**; with the key absent every code path is byte-identical to before. Two stages: a favorable excursion of `breakeven_r` (default 0.8) would move the stop to entry plus `buffer_pct`, and `lock_r` (default 1.5) would park it `lock_profit_r` (default 0.6) past entry. `buffer_pct` defaults to the modelled round trip (`2 x taker_fee_pct + 2 x slippage_pct`) and `validate_config` refuses anything narrower, because a stage-1 stop that cannot clear costs is a loss-taking stop wearing a breakeven label. The arithmetic only ever tightens — the risk gate sized the position from `plan.stop_price`, so a wider level is refused by `effective_stop()` rather than adopted — and stages derive from an excursion the caller has already observed, so a rule is never credited with protecting a bar that triggered it.

The cost model is calibrated from settled records rather than assumed, because `calculate_rr` subtracts cost from the reward **and** adds it to the risk, so the cost fraction it charges moves the entry boundary — an inflated figure silently vetoes viable proposals as `rr_too_low`. `expected_slippage_pct` and `expected_funding_pct` are the cost estimates, and they are deliberately separate from `slippage_pct`, which is the IOC limit band: the worst price we permit, a guard rather than an expectation. Realized cost is measured, not guessed — run `python scripts/cost_report.py` to compare the modelled fraction against fees and funding from settled records, realized entry slippage against the quote recorded at decision time, and cost/R against stop distance. Friction in R is `round_trip_fraction / stop_distance_pct`: because position size follows a fixed risk budget, a tighter stop buys a larger position and pays proportionally more friction, so `cost/R` rises as the stop narrows. `evaluate()` therefore refuses a stop closer to entry than `estimated_cost_fraction / max_friction_r` (0.18% / 0.10 = 1.80%) with `sl_too_tight`. The floor is derived from the cost model rather than hard-coded, so recalibrating costs moves it. This is a real rejection seen on a live trade: a 0.412% stop scored an apparently excellent rr of 8.17 and still paid 0.243R in friction alone, because the reward is measured in the same shrunken R.

 Run `python scripts/replay.py --strategy-id baseline --strategy-version challenger-1` to replay sealed snapshots offline after registering that exact strategy identity. Replay uses post-entry 1h candle extremes when available, models TP1 and 24h reductions, TP2, emergency moves and the 48h close, and applies the shared conservative cost model. It writes only `shadow_result` records and never calls private OKX APIs or changes live execution state.

Register and inspect versions with `python scripts/strategy_registry.py list` and score a challenger with `python scripts/strategy_registry.py score --strategy-id baseline --version challenger-1`. Shadow evidence is accepted only when its hash binds the registered strategy ID, version, prompt, feature set and policy; legacy or mismatched rows are counted as rejected evidence. Promotion is a separate operator action (`shadow -> canary -> active`) and requires the matching deterministic score gate.

For a new version, first register its immutable hashes with `strategy_registry.py register`, run `replay.py`, score it, then promote to canary. Only after canary validation may an operator promote it to active; retire the old active version first. These commands update SQLite status and append an audit event.

Run `python scripts/canary.py tick` after each snapshot scan. A registered `canary` strategy receives virtual positions using the same TP1 reduction, TP2, stop, emergency, 24h reduction, 48h close and cost rules as replay/live execution, but no exchange orders. Inspect `python scripts/canary.py status`; canary results remain separate from live `trade_result` records.

## Market regime gate

`scripts/regime.py` implements issue #15 form A: a deterministic, token-free regime assessment computed before each scan. It reads confirmed 1h candles and the current funding rate for the reference symbols in the tracked `state/regime.json` and derives a 14-day ATR percentile, a 24-hour trend slope and a funding extreme flag. The most defensive label of the reference set wins:

| label | condition | risk multiplier | disabled templates |
|---|---|---|---|
| `high_volatility` | ATR rank >= `atr_rank_high` or `abs(funding) >= funding_extreme_pct` | 0.5 | none |
| `choppy` | neither extreme, `abs(slope) < trend_slope_pct` | 0.75 | `B` (4h breakout) |
| `trending` | `abs(slope) >= trend_slope_pct` | 1.0 | none |

The record is sealed in SQLite as `regime/latest` and appears in `scan` output (top level and on every snapshot), so the proposer can skip a disabled template instead of spending tokens on it. The risk gate consumes it in `risk_gate.evaluate` and `size_order`: the multiplier scales the `risk_pct` ceiling and the position budget, a disabled condition is rejected with `condition_disabled_by_regime`, and the gate result embeds the exact regime view that was applied. Regime never raises a limit above `state/config.json` and never places, cancels or sizes an order itself.

The gate is neutral (multiplier 1.0, nothing disabled) when the record is missing, older than `ttl_seconds`, disabled, or unavailable, so a regime data outage cannot block trading. Thresholds live in `state/regime.json` rather than `state/config.json` on purpose: config is part of the registered strategy policy hash, and changing it would invalidate the immutable strategy identity. Inspect the current regime with `python scripts/supervisor.py regime` or `python scripts/regime.py`.

Deployments may gate the proposer's wake-up on this record: in a `choppy` regime the breakout template is already disabled and a grid is the intended instrument (see below), so waking the proposer only spends tokens and pushes `no_signal` noise. A monitor that reads `regime/latest` can keep the proposer silent while `choppy` and wake it on `trending`/`high_volatility`; the scan that refreshes the record then runs on its own schedule (README_HERMES step 13). A stale or missing regime record conservatively wakes the proposer (self-heal), never the reverse.

## Isolated grid pilot

`scripts/grid.py` (issue #18) is a separate pilot that runs an exchange-side OKX tradingBot grid. It never places, cancels or resizes a v2 order and never writes v2 execution state; it reads the v2 slot only for mutual exclusion and keeps its own records under the `grid` object kind. Grid margin is accounted separately and does **not** consume the v2 `max_margin_pct` budget.

Policy lives in the tracked `state/grid.json` and ships **disabled**. A real order requires all of: `enabled: true`, `TRADING_GRID_ENABLE_LIVE=YES`, `--confirm`, a fresh `choppy` regime, no active v2 execution, a clear v2 circuit breaker, and pilot capital within `max_capital_usdt` (hard code ceiling 100 USDT). Bounds, the native stop-loss trigger and the grid count are derived deterministically from the live price and instrument tick size.

| command | effect |
|---|---|
| `grid.py plan` | dry run: decision plus the exact request body, no exchange write |
| `grid.py doctor` | policy, connectivity, instrument, regime and pending grids |
| `grid.py status` | local records plus pending exchange grids |
| `grid.py open --confirm` | one grid order; the intent is persisted before the request |
| `grid.py stop --confirm` | stop pending grid(s) with the policy `stopType` |
| `grid.py sync` | attach exchange algo IDs to local records; never sends an order |

An unknown write result is never retried: the record is marked `unknown`, a `grid_write_unknown` alert is emitted and `sync` reconciles by client ID. A grid failure never sets the v2 circuit breaker, and the regime gate never opens a grid outside the configured `open_regimes`.

Stopping can be automatic: when the regime record turns into `close_regimes` and stays fresh, a scheduling monitor may run `grid.py stop --confirm` as a protective action (same philosophy as the deterministic v2 emergency close) and report the outcome.

Reopening can be automatic too, and has to be, or a stopped grid stays stopped until a human notices (observed: 23h uncovered on 2026-09-10/11, 10.5h on 2026-09-15 — both stretches passed with the Proposer correctly silent on `choppy`, so nothing was trading at all). With `auto_reopen: true` in `state/grid.json` (absent = off, fail-closed) the monitor reopens on the transition *into* an `open_regimes` label, damped by one hour since the last grid ended. This is not "reopen whenever nothing is running": a manual stop during `choppy` is not fought, and a grid that died on its own stop mid-`choppy` is not re-entered into the move that stopped it out. A monitor may choose *when* to ask and never *whether* it is allowed — every gate above is still evaluated by `grid.py` itself, so relaxing the monitor cannot loosen a safety check. With the switch absent, opening stays operator-gated (`--confirm` + `TRADING_GRID_ENABLE_LIVE=YES` + a fresh `choppy` regime).

## Advisory strategist layers

Two low-frequency, advisory layers sit above the deterministic chains. Neither can place an order, edit `state/config.json`, or change a running execution; both are woken by a cron that first asks a deterministic gate, so idle time costs zero tokens. Their prompt files are hashed into every artifact for traceability but are **not** part of the registered strategy identity, so editing them does not require a `strategy_version` bump.

### Grid Strategist (issue #21)

`scripts/grid_strategy.py` + `scripts/grid_strategist_prompt.md`.

1. `grid_strategy.py wake` runs `grid.plan` and returns `wake: false` unless the deterministic gate is already ready to open a grid; on `wake: true` it returns the full evidence bundle (`context`) so the model needs no exchange tools.
2. The model writes one `candidates/grid-<id>.json` and submits it with `grid_strategy.py ingest <path>`.
3. Ingest re-checks the gate, validates the suggestion against the JSON Schema and `grid.validate`, and only then seals an overlay. A suggestion that arrives when the gate is closed is stored as `rejected`, never applied.
4. `grid.py plan/open` may apply the overlay to the **next** open when `state/grid.json` has `strategist_enabled: true`. Only `upper_pct`, `lower_pct`, `grid_num` and `pilot_capital_usdt` can change; every gate field is untouchable, capital is clamped to `max_capital_usdt`, the overlay expires after `strategist_ttl_seconds`, and any policy change invalidates it. A real order still needs the deterministic gate plus a human `grid.py open --confirm`.
5. `grid_strategy.py status` shows the live overlay; `grid_strategy.py clear` drops it.

### Strategy Maker (issue #22, form B)

`scripts/strategist.py` + `scripts/strategist_prompt.md`.

1. `strategist.py wake` runs at most once per UTC day (`--force` bypasses) and returns the evidence bundle: analytics, current thresholds, tunable ranges, the regime record, registered versions and recent trade results.
2. The model writes one `candidates/strategy-<id>.json` and submits it with `strategist.py ingest <path>`. Candidates can only change the keys listed in `context.tunable`; the risk ceilings (`max_risk_pct`, `max_leverage`, `max_margin_pct`, `max_notional_pct`, `daily_drawdown_pct`), `mode` and every identity field are rejected by the schema and by `common.validate_config`.
3. `strategist.py review <id>` prints the exact config diff and **never writes `state/config.json`**.
4. `strategist.py stage <id> --version <v>` builds the full candidate configuration, registers it as a `shadow` strategy version and writes the derived config under `state/analytics/candidates/`.
5. `strategist.py replay <id>` replays sealed snapshots against that exact configuration offline. Promotion remains the operator-only `strategy_registry` path (`shadow -> canary -> active`).

### Lessons (issue #28)

`scripts/lessons.py` + `scripts/lesson_writer_prompt.md`, an advisory layer that
sits beside the two above.

1. `lessons.py wake` is silent unless a new trade settled and the last review is
   older than its interval, so idle time costs zero tokens; on `wake: true` it
   returns the evidence bundle (settled trades, analytics, active lessons, the
   shield's rules).
2. The model writes `candidates/lesson-<id>.json` and submits it with
   `lessons.py ingest`.
3. Admission is deterministic and fail-closed: a red-line match (extreme
   directional bias, widening/removing a stop, martingale averaging, overriding a
   deterministic control) or a `sample_size` below 2 is refused with the matched
   fragment named. Refusals live under `lesson_refusal`, apart from the lesson
   authority, so they can never be injected.
4. Admitted lessons carry a half-life (`ttl_days`, clamped 3..30) and stop being
   injected when they expire. `lessons.py rollback` retires every non-baseline
   lesson; the seeded baseline is exempt.
5. Lessons are consumed only as the `lessons` block of
   `state/analytics/latest.json`, which `proposer_prompt.md` already designates as
   advisory context. The prompt file is untouched, so the strategy identity hash
   is unaffected, and a lesson can never place, cancel or size an order.

## Deployment and strategy identity

Any change to `scripts/proposer_prompt.md` (or to `feature_version` or `state/config.json`) changes the immutable strategy identity hash. `strategy_registry.register` refuses to overwrite a registered version, so a prompt change **must** bump `strategy_version` in `state/config.json` in the same commit; otherwise every `Supervisor` process dies at startup with `strategy version is immutable` and the whole cron chain stops (issue #19).

Run `python scripts/proposal_check.py <path>` to pre-flight a candidate proposal against the gate that will judge it. It reproduces `supervisor.py submit` (schema validation, identity match, snapshot lookup, `evaluate`) and prints `ok`, the exact `errors`, and a `limits` block with every number a candidate must satisfy: `risk_limit`, `min_stop_distance_pct`, `min_stop_distance_atr_pct`, `rr_threshold`, `cost_fraction`, plus the snapshot's remaining validity. `proposer_prompt.md` requires the Proposer to run it and to submit only on `ok: true`, and deliberately no longer restates the arithmetic: the prompt previously hand-mirrored the cost formula, the risk ceiling and the ATR stop floor, and drifted from the gate in all three, silently destroying proposals that looked legal (see `README_HERMES.md` item 18). Read-only — it writes no state and cannot place an order.

Run the preflight after every `git pull` and before restarting cron:

```
python scripts/supervisor.py preflight
```

It prints the registered and current identity hashes and, on drift, the exact changed fields plus the remedy, and exits non-zero. A drifted `Supervisor` startup also emits a `strategy_identity_drift` critical alert before raising, so the failure is never silent.

Unit tests are deployment-independent: they read `tests/fixtures/config.json` and clear `TRADING_*` overrides, so a checkout with an uncommitted `mode: live` or an exported `TRADING_MODE=live` cannot produce false failures (issue #20). `watchdog.run_once` always returns the same keys, so a different failure path can never surface as a bare `KeyError`.

## Contracts and tests

- `scripts/schema.py`: JSON Schema v2 and direction-aware R:R.
- `scripts/risk_gate.py`: fail-closed risk, fee/funding reserve, tick/lot/contract sizing.
- The configured `symbols` list is a candidate pool. Each scan dynamically removes contracts whose exchange minimum order exceeds the current `max_notional_pct` equity cap; the risk ceiling and allow-list rules remain unchanged.
- `scripts/okx.py`: REST adapter with demo/live credential separation and unknown-write-result handling.
- `scripts/market.py`: confirmed-candle validation, ATR percentile, RSI/MACD and signal evidence.
- `scripts/supervisor.py`: inbox quarantine, TTLs, immutable hashes, review state machine and approval boundary. Ingested `proposals/` and `verdicts/` files are moved to `archive/inbox/YYYYMMDD/<folder>/` after the SQLite marker is written, so the hot inbox no longer grows without bound; the archive path is recorded in the `inbox` marker and event, and quarantined files are archived too rather than left to be re-read.
- `scripts/regime.py`: deterministic market-regime gate and risk multiplier.
- `scripts/stop_cooldown.py`: deterministic re-entry block after a protective stop.
- `scripts/lessons.py`: advisory lesson store with a fail-closed admission shield.
- `scripts/grid.py`: isolated OKX grid pilot with its own policy, records and safety gates.
- `scripts/grid_strategy.py`: advisory grid strategist (wake / context / ingest / overlay).
- `scripts/strategist.py`: advisory parameter candidate generator feeding replay and the registry.
- `scripts/cleanup.py`: dry-run-by-default repository hygiene. It lists (or with `--apply` deletes) untracked agent scratch files matching the ignored patterns and archives mailbox files whose ingest marker already exists.
- `scripts/executor.py`: idempotent order reconciliation and circuit breakers.
- `cron/`: the scheduler-side scripts (monitors, wrappers, self-tests). The cron scheduler
  resolves `script`/`monitor` names against `$HERMES_HOME/scripts/`, not against a job's
  `workdir`, so copy these into that directory and re-copy after any `git pull`. All of them
  resolve the checkout through `TRADING_SYSTEM_ROOT`. See `README_HERMES.md` §1-2 for the copy
  step and the full cron job table.

Run `python -m unittest discover -s tests -v` before deployment. Start with paper trading and verify fills, stops, partial fills, restarts, API outages and daily drawdown handling before changing to live mode.
