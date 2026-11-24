# A/B/C rule testing for main_pipeline — merge-first plan

Repo copy on approval: `.claude/abc_rule_testing_implementation_plan.md` (+ `_task.md`, `_walkthrough.md`).

## Context

32 paper trades in 8 weeks (~4/week, per-trade σ ≈ 7.9%) can't tell rule versions apart. At 95%/80%
power a two-sample test needs about 40 trades per arm for a 5-point edge and about 110 for a 3-point
edge. The 31-trade run-up pattern (#1321) was noise that the 2005–2026 sweep didn't confirm. The
open PRs #1319/#1320/#1322/#1323/#1325 add volume and signal-level A/B/C (module sleeves + random
control). Nothing yet tests the **rules** (run-up cap, sector/daily entry caps, ATR stop, sizing).
Goal: get rule evidence quickly and honestly, built **after** those PRs land and fitted to them.

## Phase 0 — Land the open PRs first (no new code until done)

**Operator decisions (2026-11-23):** the other session that owns these PRs lands them; this
session waits and does not merge them. In a bear regime, **#1325's size-down governs**
main_pipeline paper buys: #1322's `regime_derated` probe branch must honor #1325's
`bear_sizing_multiplier` instead of probing at full weight. Pass that to the owning session as a
note (or, if both PRs merge as-is, make it the first small fix PR here, before Phase 1).

Recommended order (from reading the diffs):
1. **#1323** module sleeves → 2. **#1320** outcome attribution (hard-codes `module/` ids from #1323)
   → 3. **#1319** PWA panel (imports `pilots.paper_outcomes` from #1320)
   → 4. **#1322** skip regime vetoes → 5. **#1325** bear size-down (draft; rebase onto #1322).

Known conflicts to resolve faithfully:
- `tests/test_strategy_forward_test.py` `risk_skip=` allowlist: #1322 and #1323 both rewrite it →
  union (`forward_test_sleeves.py`, `module_sleeves.py`, `main_orchestrator.py`).
- `strategy_engine.py` kill-switch block: adjacent hunks in #1322 and #1325.
- `settings_field_census.*` / `settings_liveness.json`: regenerate with the `--write` scripts on
  each rebase.
- **Semantic overlap (decided above):** #1322's `PAPER_PIPELINE_SKIP_REGIME_GATES` and #1325's
  `HMM_REGIME_GATE_MODE=size_down` both relax the bear veto. With #1325's 0.25 floor,
  `Regime_Multiplier < 1` triggers #1322's `regime_derated` probe branch, which ignores the
  multiplier. Resolution: size-down governs.

This session's Phase 0 work: check each merge on main (`gh pr view <n> --json state,mergeCommit`),
then pull main and verify the size-down/probe interaction with a targeted test before Phase 1.

**Re-plan checkpoint:** after #1323 and #1322 are on main, re-read `main_orchestrator._execute_broker_orders`
(the entry-discipline `_why_cap` branch, ~L1476–1499 on #1322) and `execution/module_sleeves.py`, and
update the file/line references below before writing code. Also look at actual sleeve cash use
for a few cycles (the account-fraction budget for rule arms depends on it).

## Phase 1 — Entry-decision log (measurement only; freeze-allowed)

**Key design point:** log **every** main_pipeline BUY candidate, taken *and* skipped, with the same
forward-return measurement for both. Comparing skipped forward returns to realized trade P&L (which
includes stop exits and sizing) would be apples to oranges.

- **New store** `data/entry_decision_store.py` (table `entry_decisions`, DB via
  `db_config.resolve_database_url()`): `cycle_id, decided_at, symbol, sector, outcome`
  (`taken` | `skipped`), `reason` (`runup_cap`, `sector_cap`, `daily_cap`, `earnings_blackout`,
  `cooldown`, `risk_gate:<check>`, `stale_quote`, `market_closed`, …), `rule_value`
  (e.g. measured 20-d run-up), `threshold`, `decision_price` + `price_source` + `price_ts` (the quote
  the cycle actually used; NULL + reason if none), `signal_score`, `strategy_id`,
  then fill columns `fwd_ret_{5,10,20}d`, `spy_ret_{5,10,20}d`, `filled_at`, `fill_status`.
- **Hook points** (all in `main_orchestrator._execute_broker_orders`; confirm lines at checkpoint).
  Note: paper BUYs come from `ctx.dashboard_df` rows (`Action Signal` contains BUY), not from the
  advisory Recommendations.
  - Per-symbol entry rules, loop ~L1470–1499 (logic in `execution/paper_entry_rules.py`): reasons
    `stop_reentry_cooldown`, `earnings_within_blackout`/`earnings_date_unavailable`,
    `runup_20d_above_max`/`runup_20d_unavailable`, `daily_entry_cap`, `sector_cap`. Today these are
    only `entry_skips[reason] += 1` plus one summary log line.
  - Cycle-wide `buys_blocked_reason` (~L1299–1425): one row per BUY candidate, same reason.
  - Probe withheld (`_probe_weight_for_row`) and the **silent drop**: Kelly ≤ 0 with probe 0
    currently hits no branch and leaves no trace. Log it as `kelly_nonpositive`.
  - Can't-size (~L1537), cash held for sleeve shorts (~L1182).
  - Risk-gate blocks: `execution/risk_gate.py::_append_block_log` already writes
    `OUTPUT_DIR/risk_gate_blocks.jsonl` (no price); record `risk_gate:<check>` from the
    `OrderResult` in the orchestrator, where the quote is known.
  - Broker rejections (stale quote, quote failure, insufficient funds).
  - Taken: after the order is accepted, with the fill price.
  - Whole-cycle drops (market closed, ADVISORY_ONLY, synthetic/abandoned) are **not** logged per
    symbol; they would only add noise.
- **Writers honor** `should_persist`: `_execute_broker_orders` receives no `ctx`, so pass a
  `may_persist=lambda: should_persist(ctx)` callback from `BrokerExecutionStep` (the
  `StrategyForwardTestStep` pattern) and check it at write time. Best-effort: a log failure never
  blocks an order or crashes the cycle.
- **Fill job** `scripts/fill_entry_decision_outcomes.py` + a daemon post-cycle call. Reuse
  `forecasting/forecast_tracker.py`'s trading-day machinery (`_due_date_et`,
  `_resolve_due_date_prices`, `closes_from_bars`) over `HistoricalStore.get_bars_bulk` (which goes
  through `get_provider()`: FMP → yfinance), rather than a new horizon/holiday implementation. A
  missing session stays pending; missing bars → NULL with `fill_status`, never 0. Excess return vs
  SPY stored alongside raw.
- **Report** `scripts/entry_decision_report.py`: per reason, mean/median excess forward return of
  skipped vs taken, with **date-clustered** standard errors (same-day names are correlated, so the
  effective n is closer to the number of distinct days). Read-only `GET /strategy/entry-decisions`
  + a section in #1319's Paper outcomes panel is an optional follow-on.
- **Settings:** `ENTRY_DECISION_LOG_ENABLED=True` (ships on, per policy).
- **Tests:** `tests/test_entry_decision_store.py` (schema, idempotent per `cycle_id+symbol+reason`,
  synthetic/abandon gate, NULL-not-zero fill), conftest isolation fixture
  `_isolate_entry_decision_db_in_tests` (via `_redirect_default_db_url`), lookahead test on the
  fill (mutate bars after the horizon → filled value unchanged). Note conftest's
  `_FEATURES_OFF_BASELINE_FOR_TESTS` zeroes all `PAPER_PIPELINE_*` rules, so each skip test turns
  its rule back on.

What Phase 1 answers on its own: for **pure entry filters** (run-up cap, sector cap, daily cap,
earnings blackout), "did the names we skipped do worse than the names we took?" That is the same
counterfactual a no-cap arm would give, at zero capital and dozens of rows a day. Caveat: forward
N-day returns don't apply the ATR stop or the exit rules, so they measure signal quality of the
skipped set, not the full trade.

## Phase 2 — Rule arms (paper enhancement; plan + PR)

Use arms only where Phase 1 can't answer: **exit and sizing rules** (ATR stop multiple/cooldown,
probe weight, Kelly vs flat) and **path-dependent interactions** (daily-cap displacement).

- **Ids:** new stdlib leaf `execution/rule_arm_ids.py` following `execution/module_sleeve_ids.py`
  (from #1323): `RULE_ARM_PREFIX="rulearm/"`, `rule_arm_id(study, arm)`, `is_rule_arm_strategy()`.
  Arm A **is** live `main_pipeline` (counts toward freeze + Kelly as today). Arms B/C get
  `rulearm/<study>/<arm>`; required because `PaperPosition`'s key is `(symbol, strategy_id)`, so
  two arms holding one symbol under `main_pipeline` would collide, and because freeze
  (`feature_freeze_status.pipeline_owned`) and Kelly (`MODEL_TRADE_STRATEGIES`,
  `_bridge_exclusion_reason`) filter on `strategy_id` only. The probe cold-start count
  (`_model_paper_closed_count`) and the daily cap (`count_filled_buys_between`) also key on
  `strategy_id`, so distinct ids keep arms from eating main_pipeline's daily entry budget.
- **Wire `experiment_arm`:** the column exists on `paper_positions/orders/closed_trades/entry_snapshots`
  and `apply_fill(..., experiment_arm=)` accepts it, but `OrderIntent` has **no** such field and
  `FMPPaperBroker` never passes it, so it is always NULL. Add `OrderIntent.experiment_arm`
  (optional), thread it through `FMPPaperBroker.submit_order` → `apply_fill`. All arms (A included)
  set `"<study>:<arm>"`.
- **Isolation:** extend #1323's `is_paper_sleeve_strategy()` to include rule arms so every existing
  isolation point (main risk context, bridge exclusion, freeze, Kelly) picks them up from one test.
  Add a `rulearm` branch to #1320's `pilots/paper_outcomes.family_of`.
- **Same signals, same day:** arms reuse the cycle's main_pipeline `records` and the same
  entry/exit code path with an `EntryRules`/`ExitRules` override object (refactor the thresholds
  in `_execute_broker_orders` into a parameter instead of reading `settings` inline; arm A passes
  the live settings, so its behavior is unchanged — pinned by a golden test). Each arm sizes off
  its own sleeve equity (`sleeve_equity()` from #1323) so per-trade % returns are comparable.
- **Budget:** `RULE_ARM_CASH` per arm and `RULE_ARM_MAX_ACCOUNT_FRACTION` via
  `apply_gross_cap`; values set at the checkpoint from observed sleeve usage so arms never crowd
  out main_pipeline.
- **Study registry:** `docs/experiments/<study>.md` + a machine-readable `execution/rule_studies.py`
  list of active studies; an arm runs only if its study is registered as active. Max 2 concurrent
  studies to keep account load bounded.
- **Tests:** isolation (arm trades never reach `transactions_store`, never counted by
  `feature_freeze_status`, not in main risk context), arm A golden-equivalence, id round-trip,
  update the AST `risk_skip` allowlist test if arms reuse `sleeve_risk_skip()`.

## Phase 3 — Pre-registered study plans (docs; before any arm starts)

`docs/experiments/README.md` (template) + one file per study. Each records: question; arms and the
one rule that differs; primary metric (per-day paired P&L difference between arms, since arms share
most trades and differ only on the marginal ones); minimum n from the power math above; **one
fixed-horizon read at the planned n** (n is far below where sequential tests help, ~400/arm), with
only a safety stop (arm drawdown limit) before then; decision rule ("adopt B if B−A > X with
p < Y"); and what counts as inconclusive. The report scripts refuse to print a verdict before the
planned n (they show progress only), which stops the "peek at 31 trades" failure.

First studies: **S1 run-up cap** via Phase 1 only (no arm). **S2 ATR stop multiple** (A: 2.5×,
B: 2.0×, C: 3.5×) as the first arm study.

## Phase 4 — Close the HMM history gap (validation-only; no live HMM change)

> **Superseded 2026-11-24:** #1326 moved the live HMM itself to BAA10Y, and #1330/#1337 re-ran the
> 2005–2026 replay on it, so the splice below was not built. See the task tracker's PR-C section.

Finding: the store already holds FRED **BAA10Y** (Moody's Baa − 10Y) back to 1986, an existing
source, so no new vendor is needed. Plan:
1. Map BAA10Y to the BAMLH0A0HYM2 scale on the 2023-09 → 2026-11 overlap (linear fit, disclosed).
2. Add a `credit_spread_source` option to `validation/pit_hmm_regime.py::PitHmmConfig`
   (`"hy_oas"` default = live, `"baa10y_spliced"` for replay).
3. **Acceptance check before trusting it:** over the overlap, the replayed HMM with the proxy must
   agree with the real-feature HMM on risk-on/off on ≥ X% of days (X pre-set, e.g. 90%). Report the
   agreement rate; if it fails, fall back to HYG/IEF from `get_provider()` and re-check.
4. Re-run the paper-rules replay (V0/V3/V3R) over 2007–2026; record in
   `docs/VALIDATION_STRATEGY_FIX_LOG.md` as diagnostic, not a gate change. Survivorship bias of
   today's universe stays disclosed, not fixed.

## Documentation step

- `docs/architecture/execution.md` (entry-decision log, rule arms, isolation list)
- `docs/architecture/testing.md` (new test files), `docs/experiments/` (new)
- `docs/regime_model_tuning_guide.md` (credit proxy option; fix its stale 2023-08-08 start date,
  the store starts 2023-09-30)
- `CLAUDE.md`/`AGENTS.md`: one line in the daemon steps / isolation description
- `docs/FEATURE_TIER_HISTORY.md` entry; PR body lists defaults changed

## Verification

- Targeted: `pytest tests/test_entry_decision_store.py tests/test_strategy_forward_test.py
  tests/test_feature_freeze_status.py tests/test_paper_marking_and_model_feed.py` + new arm tests.
- `make local-ci` before each PR (one suite at a time).
- Live check after deploy: one daemon cycle (`trigger_run`), then `sqlite3` count of
  `entry_decisions` rows by outcome/reason; next day run the fill script and confirm non-NULL
  fills with `fill_status`; `python scripts/feature_freeze_status.py` count unchanged by arm trades.

## Build team (operator, 2026-11-23: "3 or 4 agents", Opus only for complex work, Fable as advisor)

**Lead: this session (Opus).** Owns `main_orchestrator.py` and every other shared file, does all
integration, runs the single `make local-ci` per PR (one full suite at a time on the 16 GB Mac),
writes the PR, and checks every builder's result itself (a builder's report is not proof).

**Builders: up to 3 at once, Sonnet by default.** Each gets a narrow brief: its files, the
existing helpers to reuse, and what done looks like. Each runs only its own targeted tests, never
`make ci`/`local-ci`. Two writers never touch the same file; builders whose files could overlap
run in their own worktree (`isolation: "worktree"`).

| PR | Builder | Model | Owns (exclusive) |
|---|---|---|---|
| A | B1 store + tests | Sonnet (`test-writer` for tests) | `data/entry_decision_store.py`, `tests/test_entry_decision_store.py`, the conftest isolation fixture |
| A | B2 fill job + report | Sonnet | `scripts/fill_entry_decision_outcomes.py`, `scripts/entry_decision_report.py`, their tests |
| A | B3 study docs | Sonnet | `docs/experiments/README.md`, `docs/experiments/s1_runup_cap.md` |
| A | Lead | Opus | hook points in `_execute_broker_orders`, `may_persist` callback, settings, architecture docs |
| B | B1 ids + isolation | Sonnet | `execution/rule_arm_ids.py`, the `is_paper_sleeve_strategy` / `family_of` branches, id + isolation tests |
| B | B2 `experiment_arm` wiring | Sonnet | `OrderIntent` field, `FMPPaperBroker` → `apply_fill` threading, its tests |
| B | B3 rule override + arm runner | **Opus** (complex: refactors live sizing/entry code; arm A must stay bit-identical) | `EntryRules`/`ExitRules` object, arm runner module, arm-A golden test; the `_execute_broker_orders` edit goes through the lead |
| C | B4 HMM credit proxy | **Opus** (complex: regime-model numerics, agreement check, replay) | `validation/pit_hmm_regime.py` option, replay script, FIX_LOG entry |

Opus is used only where a mistake changes what the paper account trades or what a validation
verdict says (B3 in PR-B, B4 in PR-C). PR-C has no file overlap with A/B, so B4 can run alongside
them once Phase 0 is done.

**Advisor: Fable (`model: "fable"`), read-only, never writes code.** Called at fixed points:
1. **Re-plan checkpoint** (after #1322/#1323 land): give it the merged `_execute_broker_orders`,
   `execution/module_sleeves.py` and this plan; ask for bottlenecks, a simpler design, or a
   cheaper way to get the same evidence.
2. **When stuck:** a test still fails after two fix attempts, or a design choice keeps reopening.
   Give it the code and the failure, not my theory of the cause.
3. **Pre-PR review** of each PR's full diff: an independent read for correctness, lookahead,
   CONSTRAINT #4/#6 and isolation leaks. Give it the diff, not my summary.
4. **Study design review** before an arm starts: the power math, the decision rule and the
   pre-registered read point.

Fable's findings are advice: the lead checks each one against the code before acting, and records
any change of plan in the task tracker.

## PR breakdown

PR-A entry-decision log (Phase 1 + S1 study doc) → PR-B rule arms + S2 (Phases 2–3) → PR-C HMM
credit proxy replay (Phase 4, independent; can run in parallel after Phase 0).

## Changes from the approved plan (re-plan checkpoint, Fable review, 2026-11-23)

All of #1319/#1320/#1322/#1323/#1325 are on main. The design changes below were checked
against the merged code before they were adopted.

**PR-A (entry-decision log)**
- One row per `(cycle_id, symbol, strategy_id)`. Every row carries each entry rule's own
  verdict as a column (`rule_runup`, `rule_earnings`, `rule_cooldown`, `rule_caps`),
  computed with the pure `paper_entry_rules` helpers (`EntryBudget.check` does not spend).
  A name skipped by one rule still records what the others would have done.
- Analysis unit: one row per `(trading_date, symbol)`. The taken row wins; otherwise it is
  the first skip of the day. Standard errors are clustered two ways, by date and by symbol.
  Results are descriptive and are stratified by Kelly tercile.
- Decision price: the dashboard price, for both groups. `fill_price` is kept separately.
  Forward returns are close-to-close on stored adjusted bars, and horizons are counted in
  bar rows (NYSE sessions), not `BDay`.
- Flush once in a `finally`, so the kill-switch returns are covered. Dry runs log nothing.
  `may_persist` is checked at write time.
- `scripts/entry_rule_snapshot_replay.py`: a cheap, descriptive pre-read of S1 over the
  saved state snapshots (about 45 days).
- The fill job runs manually or on a schedule for now. A daemon post-cycle call is a
  follow-up.

**PR-B (rule arms)**
- S2 (ATR stop multiple) starts as a zero-capital shadow evaluation of `evaluate_atr_stops`
  at 2.0, 2.5 and 3.5 over held positions. Arms come only if that evaluation is inconclusive.
- The arm runner is modeled on `module_sleeves.run_module_sleeves`. Arm A is a sleeve
  replica (`rulearm/<study>/a`), not live main_pipeline. Live main_pipeline stays unchanged,
  so there is no refactor of `_execute_broker_orders` into an `EntryRules` object and no
  arm-A golden test against live code.
