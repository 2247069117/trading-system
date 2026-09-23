# Hermes deployment runbook

This repository is a risk-controlled workflow, not a standalone exchange client. Hermes runs
the model workers (proposer, verifier, advisors) as **untrusted** processes and invokes
`scripts/supervisor.py` for every deterministic promotion step. No model may place, cancel or
modify an order.

Model choice is **entirely yours**. Nothing here depends on a specific vendor or model name:
the workers only need to be able to read a prompt file, run a CLI, and write one JSON object.
Pick whatever model you have — a cheap fast one for the proposer and executors, a stronger
reasoning one for the verifier, and anything available for the advisory layers. The
deterministic layer enforces the contract regardless of which model produced the JSON.

## 0. One-time setup

```bash
git clone <this repo> trading_system
cd trading_system
export TRADING_SYSTEM_ROOT="$PWD"      # every cron script honours this

# Python deps (PEP 668 hosts: use a venv, never the system interpreter)
uv venv .venv && uv pip install -r requirements.txt
```

Credentials live in the Hermes environment, never in this repository:

| variable | meaning |
|---|---|
| `OKX_DEMO_API_KEY` / `OKX_DEMO_SECRET_KEY` / `OKX_DEMO_PASSPHRASE` | simulated-trading keys |
| `OKX_LIVE_API_KEY` / `OKX_LIVE_SECRET_KEY` / `OKX_LIVE_PASSPHRASE` | live keys |
| `TRADING_MODE` | `demo` or `live` |
| `TRADING_ENABLE_LIVE` | must be exactly `YES` for live mode |
| `TRADING_ALERT_WEBHOOK_URL` | optional alert sink |
| `TRADING_WATCHDOG_MAX_AGE_SECONDS` | heartbeat age limit, 30-3600 (default 180) |
| `TRADING_WATCHDOG_FAILURE_THRESHOLD` | consecutive transport failures before halt, 1-10 (default 3) |
| `TRADING_SETTLEMENT_GAP_SECONDS` | grace before an unsettled close is flagged (default 3600) |
| `TRADING_GRID_ENABLE_LIVE` | must be exactly `YES` to allow a real grid order |

`state/config.json` ships as `demo`. Live also needs `mode: live` in that file. Start on demo,
verify fills/stops/partial fills/restarts/outages/drawdown, and only then go live.

### Verify the checkout before adding credentials

The credential-free surface is the smoke test for a new machine — all of it works on a bare
clone, so run it first and only then wire keys:

```bash
TRADING_MODE=demo python3 scripts/supervisor.py preflight   # strategy identity
TRADING_MODE=demo python3 scripts/supervisor.py schema      # JSON contracts
TRADING_MODE=demo python3 scripts/supervisor.py status      # runtime state machine
python -m unittest discover -s tests                        # 233 tests, no network
```

### OKX account prerequisites (not optional)

`scan` calls the private account endpoint to derive the equity-based notional cap, so it needs
credentials **and** an account configured the way the engine assumes. `doctor` is the
diagnostic; it fails closed with a specific reason rather than guessing:

- **Single-currency margin mode (`acctLv=2`) with `net_mode`** — the engine runs one net
  position per symbol on a dedicated account. A different account level or a long/short
  position mode raises `requires OKX single-currency margin (acctLv=2), net_mode` on the very
  first `scan`, before any order is considered.
- **A dedicated account**: the executor reconciles by assuming it owns every position and
  order it can see. Any unrelated position or manual order makes the engine halt with
  `unexpected positions in dedicated account` / `orphan exchange order or algo order`.
- **Isolated margin per position** — the executor sets it and verifies it, halting on mismatch.
- **Demo vs live keys are separate credential families.** A live key does nothing for a process
  expecting `OKX_DEMO_*`; simulated-trading keys must be created in the OKX demo UI.

Run `python scripts/supervisor.py doctor` once credentials are in place: it prints the mode,
account, positions, open orders, algo orders and the eligible instrument list, which is exactly
what `scan` is about to consume.

## 1. Cron scripts

The cron scheduler resolves `script` / `monitor` names against **`$HERMES_HOME/scripts/`**
(commonly `/opt/data/scripts/`), *not* against the job's `workdir`. Copy every file from this
repository's `cron/` directory into that scripts directory, and keep them in sync after every
`git pull`:

```bash
cp cron/*.py cron/*.sh "$HERMES_HOME/scripts/"     # $HERMES_HOME defaults to /opt/data
```

These scripts are deliberately stdlib-only where they run under the scheduler's system Python.
They all resolve the checkout through `TRADING_SYSTEM_ROOT`, so nothing is tied to one host
layout. Run every self-test after any edit — each one pins a wake-policy invariant that a
careless change would otherwise break silently:

```bash
python3 "$HERMES_HOME/scripts/lessons_monitor_selftest.py"
python3 "$HERMES_HOME/scripts/grid_monitor_selftest.py"
python3 "$HERMES_HOME/scripts/proposer_monitor_selftest.py"
python3 "$HERMES_HOME/scripts/verifier_monitor_selftest.py"
python3 "$HERMES_HOME/scripts/autopromote_monitor_selftest.py"
```

`verifier_monitor_selftest.py` in particular pins the *sticky-on-empty* token: the monitor
must re-emit its last non-empty output when the pending list empties, because the framework
wakes the agent on any byte change. Falling back to `""` there means every reviewed proposal
triggers one extra agent run that has nothing to review.

## 2. Cron jobs to create

Create these with your scheduler of choice (e.g. `cronjob_manage`). **Only the three model
jobs need a model assignment** — set each to whatever you are running; the table's "model"
column is a suggestion, not a requirement. Jobs marked `no_agent` are pure scripts: their
stdout is the delivery, and empty stdout sends nothing.

| # | job name | schedule | kind | script / monitor | model | deliver |
|---|---|---|---|---|---|---|
| 1 | trading-scan | `*/15 * * * *` | script only | `supervisor_scan.sh` | — | `local` |
| 2 | trading-proposer | `*/15 * * * *` | agent | monitor `proposer_monitor.py` | cheap/fast | your chat |
| 3 | trading-verifier | `*/5 * * * *` | agent | monitor `verifier_monitor.py` | strong/reasoning | your chat |
| 4 | trading-executor | `*/5 * * * *` | agent | monitor `executor_monitor.py` | cheap/fast | your chat |
| 5 | trading-watchdog | `*/2 * * * *` | script only | `watchdog.py` | — | `local` |
| 6 | trading-emergency | `* * * * *` | script only | `emergency_detector.py` | — | `local` |
| 7 | trading-canary | `*/5 * * * *` | script only | `canary_tick.sh` | — | `local` |
| 8 | trading-analytics | `17 * * * *` | script only | `analytics.py` | — | `local` |
| 9 | trading-ledger-check | `43 * * * *` | script only | `ledger_monitor.py` | — | your chat |
| 10 | trading-grid-monitor | `*/5 * * * *` | script only | `grid_monitor.py` | — | your chat |
| 11 | trading-lesson-writer | `*/30 * * * *` | agent | monitor `lessons_monitor.py` | any | your chat |

Optional advisory layers — add them only once you actually want the behaviour (see §4):

| # | job name | schedule | kind | script / monitor | model |
|---|---|---|---|---|---|
| 12 | trading-grid-strategist | `*/15 * * * *` | agent | gate on `grid_strategy.py wake` | any |
| 13 | trading-strategy-maker | daily | agent | gate on `strategist.py wake` | strong/reasoning |

`workdir` for the three agent jobs should be the checkout (so relative paths and the repo's
`AGENTS.md`-style context resolve). Keep the detailed protocol in the repository's
`scripts/*_prompt.md` files and let each cron prompt say "read that file and follow it",
plus one line pinning the **output language** you want — a model that reads an English
protocol file will happily write its final push in English otherwise.

## 3. Steady-state operation

1. Install `requirements.txt`, set `TRADING_SYSTEM_ROOT`, and leave `state/config.json` in
   `demo` mode.
2. After every `git pull`, run `python scripts/supervisor.py preflight` **before** restarting
   cron. Any change to `scripts/proposer_prompt.md`, `feature_version` or `state/config.json`
   changes the immutable strategy identity and **must** bump `state/config.json`
   `strategy_version` in the same commit; otherwise every Supervisor process fails at startup
   with `strategy version is immutable` and the cron chain stops (issue #19).
3. Run the proposer on its schedule. It writes an immutable v2 proposal with a market snapshot.
4. Run the verifier monitor frequently and review each pending proposal. The verifier writes an
   immutable pass or reject verdict. A review releases the runtime lock while it collects
   evidence and then re-acquires it, so a collision with a concurrent tick is possible there:
   that acquisition retries briefly and, if it still cannot win the lock, rejects the proposal
   as `review_lock_busy` (with a warning alert). The monitor only surfaces `pending` proposals,
   so a record left in `preparing` (the pre-fix behaviour, issue #26) would never be retried,
   would expire unused at its TTL and would still count as a cooldown source. Treat
   `review_lock_busy` as an unavailable proposal and skip it.
5. Invoke `supervisor.py verdict verdict.json`; it validates the schema, hash, TTL, symbol
   allow-list and risk gate, then `tick` atomically claims the single execution slot and starts
   the deterministic executor.
6. The executor reconciles the claimed execution with OKX using client order IDs and
   reduce-only protection orders. Quantity must use OKX instrument metadata.
7. Run `python scripts/watchdog.py --run` as a separate process. It checks `health.json`,
   SQLite integrity/state, orphan exchange state, and the real exchange-native stop for every
   active position. Missing protection is checked again under `runtime.lock` before one
   reduce-only close is submitted, so an in-flight supervisor stop attachment wins the race.
   The supervisor refreshes `health.json` independently of the lock and an active execution
   receives a bounded 2x heartbeat-age allowance.
8. Run `emergency_detector.py` as a compatibility cron if needed. It delegates to
   `supervisor tick`; protective closes are deterministic and do not require model dual-sign
   approval.
9. Run `python scripts/analytics.py` on a separate schedule. Its learning candidates are
   read-only recommendations and require backtest plus operator approval before any policy
   change.
10. For a registered canary version, run `python scripts/canary.py tick` after each snapshot
    scan and inspect `python scripts/canary.py status`. Canary positions are virtual, follow the
    replay/live partial and time-exit rules, and never call private OKX order APIs.

11. Advisory grid strategist (never live by itself): run `python scripts/grid_strategy.py wake`
    from a monitor-gated cron. Only on `wake: true` wake the model with
    `scripts/grid_strategist_prompt.md`, then submit its JSON with `grid_strategy.py ingest`.
    The overlay applies only when `state/grid.json` has `strategist_enabled: true`, and a real
    order still needs `grid.py open --confirm`.

12. Advisory strategy maker (never live by itself): run `python scripts/strategist.py wake` once
    a day. Only on `wake: true` wake the model with `scripts/strategist_prompt.md`, then
    `ingest` -> `review` -> `stage --version <v>` -> `replay` -> `strategy_registry.py score`;
    promotion stays operator-only.

13. Keep `regime/latest` and the sealed snapshots fresh independently of the proposer:
    schedule `python scripts/supervisor.py scan` as a pure script (e.g. every 15 minutes,
    stdout to a file, no push). Gate the proposer's wake-up on the regime label — silent while
    `choppy` (the grid covers that regime and template B is disabled), waking on
    `trending`/`high_volatility` or when the regime record is stale or missing (conservative
    self-heal). This removes `no_signal` token burn and push noise without starving the
    verifier/canary/replay data chain. Grid stopping can likewise be automated: when the fresh
    regime label is in `state/grid.json` `close_regimes`, run `grid.py stop --confirm` as a
    protective action.

    Grid coverage also has to come back on its own. A monitor that only ever stops leaves the
    book uncovered until a human notices: that happened for 23h on 2026-09-10/11 and again for
    10.5h on 2026-09-15, both times while the Proposer was correctly silent on a `choppy`
    regime — so nothing at all was trading. `auto_reopen: true` in `state/grid.json` (absent =
    off, fail-closed) makes the monitor reopen on the transition *into* an open regime, damped
    by one hour since the last grid ended. It deliberately does not mean "reopen whenever
    nothing is running": a manual stop during `choppy` is not fought, and a grid that died on
    its own stop mid-`choppy` is not immediately re-entered into the move that just stopped it
    out. The monitor decides only *when* to ask — every hard gate stays in `grid.py`'s own open
    gate (fresh regime, v2 flat, circuit breaker, equity, spread), so a relaxed monitor can
    never loosen a safety check. Confirming coverage re-arms the episode, because a reminder
    consumed early in a long `choppy` stretch would otherwise silence the next loss of coverage
    for the rest of that episode.

14. Reconcile the book against the exchange: `python scripts/ledger.py` compares the account's
    own bills (trade PnL + fees + funding) with the settled `trade_result` rows and prints a
    report; run it hourly from a no-agent cron so any output is an incident. This check is not
    optional, because every local figure is derived — the executor groups fills, scales them
    and merges costs — and every downstream reader consults that same derived number, so a
    mistake is invisible until the equity curve quietly disagrees with reality. Two defects of
    exactly that kind were found only by this comparison: contract quantity was used as base
    units without `ctVal * ctMult` (issue #23, 100x in both directions depending on instrument)
    and funding was summed from the newest bills for a symbol instead of the position's own
    lifetime (issue #25). Note when touching settlement: the bills endpoint pages by `billId`
    and ignores millisecond timestamp filters, so windows are applied client-side by `ts`, and
    funding amounts live in the `pnl` field of type-8 bills. Repair history with
    `python scripts/settlement_repair.py` (dry run by default; `--apply` plus
    `TRADING_SETTLEMENT_REPAIR=YES` to write, original values kept under `correction`). Keep
    operational anchors such as the comparison start in the store, never in `state/config.json`
    — that file's digest is `policy_hash`, so an operational key there fails preflight as a
    strategy change. Two window rules keep the comparison honest (learned 2026-09-13, when an
    hourly false alarm ran for a day): the two sides are cut by different clocks (bills by
    `ts`, local trades by `closed_at`), so (a) the stored anchor wins over the rolling window —
    a rolling cut inside a booked trade drops its entry-fee/funding bills from one side only
    and reads as drift; and (b) the bills of executions still `active` are attributed to them
    by symbol and `entry_at` and subtracted from both sides, because an open position is billed
    but not booked until it settles. With the anchor winning, one bills page no longer covers
    the window: `bills_covering()` pages back by `billId` (`okx.bills(..., after=)`) and,
    because the live endpoint retains only about a week, continues into
    `okx.bills_archive()` (`/account/bills-archive`, same id space) — reading one source and
    treating its empty page as the end of history drops the window's oldest rows and they read
    as drift. A window that outruns the page budget reports `unknown`, never `ok`.

15. Block re-entry after a protective stop: `stop_cooldown.py` classifies every closed execution
    and rejects a new proposal for a symbol whose most recent close was a stop-out, for
    `stop_out_cooldown_seconds` (default 14400). The classifier is evidence-based because the
    exit reason alone is not enough: the executor records `stop_loss` only when its own soft
    stop fires, while an exchange-native stop trigger leaves the position simply gone on the
    next tick, so the execution closes as `exchange_flat` with no strategy-issued close order.
    Both real stop-outs in the reference deployment took that second path, so a rule matching
    `stop_loss` alone would have blocked nothing. Strategy-issued closes (`tp1`, `tp2`,
    `time_reduce`, `time_close`, `circuit_breaker`, `daily_drawdown`, `unprotected`) are not
    stop-outs, and neither is `emergency`: the 3% adverse-move kill switch is a volatility
    circuit breaker, not a statement about the thesis, and it already has its own
    halt/heartbeat recovery path. A rejection carries `rejection: stop_out_cooldown` plus the
    evidence and the age, and it is a technical rejection, so it does not itself become a
    `symbol_direction_cooldown` source. Set the key to 0 to disable the rule.

16. A protective stop ladder sells the tail that pays (measured, then reverted). Four of the five
    settled trades gave back an excursion of >=0.8R and never reached half of TP1, so a ladder
    locking breakeven at 0.8R and 0.6R of profit at 1.5R was implemented in `ratchet.py`, wired
    into `executor.py`, and measured against the sealed snapshots. It made expectancy worse (mean
    R -0.422 vs -0.407; profit factor 0.157 vs 0.246). Two further findings matter more than that
    headline, and both are traps for the next person:

    (a) **A "breakeven" stop that does not clear the round trip is a loss-taking stop.** The first
    test set `buffer_pct = 0.002` (0.2% above entry) while the cost model charges
    `taker_fee_pct*2 + slippage_pct*2 = 0.0052`. Every one of the 151 stage-1 exits therefore
    booked a guaranteed -0.32% of notional, averaging -0.42R, and **0 of 151 were net wins**; 44 of
    them were baseline winners converted into losses. That single mis-set parameter, not the idea
    of protecting profit, produced the 2.2-point win-rate drop. `validate_config` now refuses a
    buffer below the configured round trip, and the shipped default is the round trip itself.

    (b) **A stop already through the market must not be filled at the stop price.** Correcting the
    buffer appeared to reverse the verdict - wider buffers improved mean R monotonically up to
    -0.229 at `buffer_pct = 0.0150`, beating baseline on four of five measures. That was an
    artifact: typical risk here is ~0.79% of entry, so a peak of 0.8R is only ~0.63%, and any wider
    buffer parks the stage-1 stop ABOVE the peak that triggered it - the stop is then already past
    the market and must fire at once, yet `_advance_simulation` still booked the fill at the stop
    price. Re-running with an honest fill (use the observed price when the stop is behind it)
    removed the entire gain: **505 fabricated fills at 0.0150**, and every setting loses to
    baseline (-0.4651 / -0.4778 / -0.4744 / -0.4750 vs -0.4402). The same check shows the
    baseline itself carries 164 optimistic gap-through fills worth ~0.034R, which is a
    pre-existing property of the cost model, not of the ladder.

    Verdict unchanged, reason now solid: on honest fills no buffer setting beats the baseline, and
    the payoff tail is cut throughout (top decile -34R at the original setting). The mechanism is
    structural: this book wins ~27% of trades against TP1 targets of 3.8-6.5R, so it is paid by
    the right tail, and any exit that tightens early clips exactly those trades. Weigh that against
    every future "protect the profit" idea before implementing one. The executor integration was
    reverted - an amendment path nothing enables is dead code, and "the executor can now move a
    stop" is a precondition for a future rule, not a benefit of its own. What remains is the
    measurement rig (`ratchet.py` + the ladder in `replay.py`, off by default) and the config
    guards, so a future exit rule can be priced against this result instead of implemented on
    faith. Note for whoever revives it: moving a stop is a cancel plus a replace (`okx.py` has no
    amend), so the replacement must be **placed and verified before** the old stop is cancelled -
    the reverse order leaves a window with no stop at all - and any ownership check must accept
    every id the execution has ever held, or a failed cancel reads as a foreign algo and trips the
    orphan halt.

17. Calibrate the cost model against settled records, because it decides entries. `calculate_rr`
    subtracts cost from the reward AND adds it to the risk, so the cost fraction moves the entry
    boundary twice over: at the old 0.32% a proposal with a 1% stop and a 2.5% target scored
    rr = 1.652 and was rejected as `rr_too_low`, while at the measured 0.107% the same proposal
    scores 2.182 and passes a `strong` floor of 2.0. The gate was therefore vetoing viable trades
    with a figure that was ~3x the truth, which is throughput lost for no reason. Two root causes:
    `slippage_pct` (0.002) is the IOC limit band - the worst price we permit - and billing that
    bound as *expected* cost is a category error, so the estimate now lives in separate
    `expected_slippage_pct` / `expected_funding_pct` keys while the guard band keeps bounding the
    order; and `funding_reserve_pct` (0.002) was ~27x the funding actually paid (measured mean
    0.0073% of notional over 0.3-48h holds, max 0.0216%). Real taker fees are 0.05% per side,
    not the 0.06% the config claimed. The measured round trip is ~0.107% of notional against
    the 0.52% the replay charged, so **every earlier replay verdict was computed against ~5x
    the real friction** and must be treated as pessimistic - including the readings that
    concluded the entry logic had no edge. `scripts/cost_report.py` is the feedback loop that
    keeps this honest: it compares the modelled fraction against realized fees and funding,
    reports realized entry slippage against the quote now recorded at decision time
    (`execution.entry_quote`), and prints the stop distance needed for a given friction budget.
    That last figure matters because friction in R is exactly `round_trip_fraction /
    stop_distance_pct` - size follows a fixed risk budget, so a tighter stop buys a bigger
    position and pays proportionally more friction (measured: 0.243R at a 0.412% stop, 0.071R at
    1.705%). Tightening a stop is a friction multiplier, not a risk reducer. `evaluate()` therefore
    enforces the identity directly: a stop closer to entry than `estimated_cost_fraction /
    max_friction_r` is refused with `sl_too_tight`, and the floor is derived rather than
    hard-coded so a recalibration moves it (`max_friction_r` defaults to 0.10R, giving 1.80%).
    The reason this needs its own gate rather than trust in the R:R test: a tight stop *inflates*
    apparent R:R, because the reward is measured in the same shrunken R. The real 0.412% stop
    scored rr 8.17 and still lost money on friction alone, so `rr_too_low` would never have
    caught it. `proposer_prompt.md` discloses the floor so the Proposer self-filters instead of
    earning quarantined rounds; that is why this rode with a `strategy_version` bump.

18. Never let a prompt restate the gate's arithmetic. Three separate drifts, all silent, all
    costing real proposals: the cost formula (the prompt kept `2*taker_fee_pct+funding_reserve_pct`
    after the model was recalibrated), the risk ceiling (the prompt described the regime
    multiplier as sizing the position down and told the Proposer a proposal at the strength cap
    was fine, while `evaluate` computes `min(max_risk_pct, strength cap) * risk_multiplier` - so
    `risk_budget_exceeded` became the largest single gate error at 34% of all proposals, 18 of
    those 23 legal against the cap alone), and the ATR stop floor (never mentioned in the prompt
    at all, yet `sl_inside_atr` refuses any stop closer to entry than one ATR, and it is now the
    dominant recent error). One of these had even been *pinned by a test asserting the wrong
    wording*, so the suite stayed green throughout. The durable fix is not a fourth patch:
    `scripts/proposal_check.py` runs the real gate on a candidate and prints both its verdict and
    a `limits` block (`risk_limit`, both stop floors, `rr_threshold`, `cost_fraction`, snapshot
    validity), and `proposer_prompt.md` now requires running it and submitting only on
    `ok: true` rather than restating any formula. The checker resolves the regime through
    `gate_view`, the same call `evaluate` makes, because reading the multiplier directly would
    print a limit the gate is not enforcing - the identical two-places-disagree defect. Its tests
    assert each printed limit at its boundary: a candidate on the printed limit must pass the
    corresponding check and one just past it must fail, which is what makes the numbers
    actionable rather than decorative. Historical proposals cannot validate a checker like this
    (aged snapshots, a moved regime and a gate that has since gained a rule make every
    comparison meaningless), so validate against the live gate in a test instead.

    Also worth recording from the same audit: date every loss before fixing it. `stale_snapshot`
    (13 occurrences) looked like a live TTL race, but its last occurrence was four days earlier -
    already fixed - while the `*_skipped.json` quarantine storm (71 events) had stopped the day
    the prompt banned those files. Only the verdict-quarantine class (`no live review`) and
    `sl_inside_atr` were still active.

19. Measure gross before costs, and always against a null control. Two habits that would have
    saved this project's earlier reversals:

    *Gross first.* The mechanical candidate population scores gross **+0.0498R** - essentially
    zero BEFORE any cost assumption - so "no edge" holds regardless of how the cost model is
    calibrated. The 4.5x friction overestimate was real and worth fixing, but it was never the
    reason the entry logic fails to make money. Reading gross first would have made that
    obvious without the round trip.

    *Null control.* The population is credibly negative at the policy horizon (54 blocks,
    95% CI [-0.54, -0.12]R, P(net<=0)=0.999), but a negative number alone does not say whether
    the signals fail to SELECT entries or the exit template loses on ANY entry - and those
    demand opposite responses. So rebuild the same arm with entries chosen by a seeded coin:
    signals -0.3784R vs random -0.3591R, difference -0.0194R, and reversing the direction is
    also negative (-0.3992R). The exit mix is nearly identical either way (stop_loss 66% vs
    67%). So the loss is the TEMPLATE, not the selection: tuning A/B/C cannot help, and a
    (stop, target, hold) grid on an entry-agnostic arm is gross-negative in every cell. Only a
    signal carrying real directional information changes that.
20. A hardcoded measurement window is a silent lie about the strategy. `replay.py` ran with
    `horizon=16`, which at the observed 900s scan cadence is 4.0 HOURS, while policy holds
    `close_at_hours=48` and the five settled trades ran 0.3h-48.0h. The rig was therefore
    closing 79% of simulated trades on a truncation the live system never applies, and
    reporting the truncation as the outcome: 4h gross +0.0162R vs 48h gross -0.1725R. Note the
    direction - the truncation was FLATTERING the strategy, so it hid nothing and the earlier
    "no edge" verdict was right for the wrong reason and at the wrong magnitude. `policy_horizon`
    now derives the window from `close_at_hours`, and a test pins the window to the policy so
    the two cannot decouple again.
21. Changing a measurement rule must change the evidence version. `shadow_id` embeds
    `simulation_version` and `replay` never overwrites an existing `shadow_result`, while
    `_strategy_evidence` keeps only records whose version matches. So a corrected horizon under
    the old version would have been silently discarded in favour of the stale 4h record it
    collided with - the rig would have kept repeating the wrong numbers while appearing to
    recompute. `EVIDENCE_MODEL_VERSION` moved to `execution-model-4` in the same commit.
22. Report how many blocks a bootstrap actually resampled. Condition C looked like a discovery
    (gross +0.2784R at 4h, net +0.1147R, win 66.9%) but it is the best cell of a 9-15 cell scan
    whose sign flips with the horizon (+0.4184R at 24h, +0.0127R at 48h) and whose halves
    disagree (-0.1715R / +0.6508R). A block bootstrap reported P(net<=0)=0.000 - produced by
    resampling THREE 25-wide blocks, which cannot generate a p-value at all. The fix is to have
    the bootstrap return its block count and to refuse to quote an interval below ~8 blocks.
23. `choppy` is a residual class, not a measurement of range-boundness — and it is the grid's
    open gate. `regime.classify` assigns it in the `else` branch, i.e. "ATR rank below the 90th
    percentile AND |168h slope| below the trend threshold". Consequences that hold as code-level
    facts, independent of any statistic: it is the majority label (observed 450/606 = **74%** of
    windows, so the gate permits opening most of the time and is barely a filter), and its trend
    test looks back **7 days**, which cannot speak to whether the next 24 hours stays contained.
    Do not "fix" this by fitting a threshold on the stored snapshots — see item 24.

24. Count INDEPENDENT windows, not rows, and run a power calculation before tuning any gate.
    A tempting stratification appeared here: escape rate at a ±3% band 0% / 28% / 19% / 19% / 0.8%
    across ATR-rank quintiles, with `choppy` at 15.1% vs a 13.5% base rate. All of it came from
    **607 rows stepped by 1 with a 96-bar forward window** — adjacent rows share 95 of 96 bars,
    so the sample is really about **7 independent 24h windows**, and the tidy quintiles were six
    episodes counted many times. On the 7 independent windows nothing separates (`choppy` 1/4,
    `high_volatility` 1/3). Power analysis: distinguishing 13.5% from 8% needs ~496 independent
    24h windows (~496 days); 13.5% from 5% needs ~181. Pooling all five symbols reaches only
    ~35. So "which gate rule is better" was unanswerable, and the honest move was to retract the
    claim and change nothing — including retracting a proposed improvement. Always compute
    `rows / forward_window` and next to it the sample size a decision would require; a large
    required-n is itself the answer to "should we tune this now?".
25. Separate structural from statistical claims, because only one of them can be retracted.
    "`choppy` is a residual class covering 74% of windows" is a code fact that stands forever;
    "`choppy` has a higher escape rate" is a statistical claim this data cannot support. Mixing
    them lets a retractable statistic drag down an unretractable structural finding — and the
    structural one is the stronger: a class defined as "not extreme" cannot be a positive filter
    for range-boundness, no matter how it scores on one sample. Also note what the structural
    reading adds here: at the live ±8% parameters the 24h escape rate was **0%**, so the failure
    mode is NOT leaving the range — it is accumulating inventory during a downtrend and realising
    the float on close. Any "predict range-boundness" gate would be solving a non-bottleneck.

26. Lessons (advisory, never live): a closed trade should not be forgotten the moment it
    settles, but an agent must not decide what becomes operational memory either. Run
    `python scripts/lessons.py wake` from a monitor-gated cron — it is silent unless a new trade
    settled and the last review is older than its interval, so idle time costs zero tokens. On
    `wake: true`, wake the model with `scripts/lesson_writer_prompt.md` and submit each
    candidate with `lessons.py ingest`. Admission is deterministic and fail-closed:
    `audit_lesson()` refuses any lesson whose text argues for an extreme directional bias, for
    widening or removing a stop, for martingale averaging into a loser, or for overriding the
    deterministic controls — naming the matched fragment — and refuses any lesson whose
    `sample_size` is below 2, because one trade is an anecdote. Evidence is a list of
    `execution_id` values from `context.evidence_catalog`, expanded by the store into verified
    facts, so a lesson cannot misattribute a trade; an id that is not in the book is refused as
    `unverifiable_evidence`, and a trade count in the rule text that the book does not support
    is refused as `unverifiable_count`. Refusals are stored under `lesson_refusal`, deliberately
    apart from the lesson authority, so a refused lesson can never be injected and can never
    masquerade as a corrupt record. Every admitted lesson carries a half-life (`ttl_days`,
    clamped to 3..30) and stops being injected when it expires; the seeded baseline is exempt,
    and `lessons.py rollback` retires every non-baseline lesson without touching it. The store
    is versioned and compare-and-set: mutating calls echo the version they read, and a damaged
    record raises `MemoryCorruptError` instead of being silently replaced. Lessons reach the
    proposer only as the `lessons` block of `state/analytics/latest.json`, which the prompt
    already designates as context that is never permission to trade — so `proposer_prompt.md`
    is untouched and the strategy identity hash stays valid. Inspect with `lessons.py status` /
    `lessons.py list` (the listing reports the *effective* status, so a retired lesson is never
    shown as active).

## 4. Advisory layers: gate them on evidence, not on time

`grid_strategy.py` and `strategist.py` (and the lesson writer) each expose a `wake` command
that answers a deterministic question first. Wire them as monitor-gated jobs so the model is
only woken when there is something real to decide. Two rules that matter:

- The monitor must print a **constant** string when idle. If it echoes a human-readable reason
  that changes over time (e.g. "reviewed 47 minutes ago"), the output hash changes every tick
  and the agent is woken every tick to do nothing.
- The monitor must not consume the state it gates. `lessons.py` therefore exposes a read-only
  `peek` for the monitor and a state-recording `wake` for the agent; a monitor that called
  `wake` would eat the very wake the agent needs.

## 5. Live deployment

Set both `TRADING_MODE=live` and `TRADING_ENABLE_LIVE=YES` in the Hermes process environment.
Keep the tracked configuration in `demo` and maintain the live override as a deployment-local
change. Keep API keys outside the repository.

## 6. Strategy identity

Any change to `scripts/proposer_prompt.md`, `feature_version` or `state/config.json` changes the
registered identity hash. Bump `strategy_version` in the same commit, then:

```bash
python scripts/supervisor.py preflight
```

It prints the registered and current hashes and, on drift, the exact changed fields plus the
remedy, and exits non-zero. A drifted `Supervisor` startup also emits a `strategy_identity_drift`
critical alert before raising, so the failure is never silent. The advisory prompts
(`strategist_prompt.md`, `grid_strategist_prompt.md`, `lesson_writer_prompt.md`) are
deliberately **not** part of the identity, so editing them needs no bump.

## 7. Tests

```bash
python -m unittest discover -s tests -v
```

Tests are deployment-independent: they read `tests/fixtures/config.json` and clear `TRADING_*`
overrides, so a checkout with an uncommitted `mode: live` cannot produce false failures
(issue #20). Run them before every deployment.
