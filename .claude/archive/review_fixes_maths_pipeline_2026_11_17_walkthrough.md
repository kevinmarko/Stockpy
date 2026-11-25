# Walkthrough — code-review fixes: maths, bugs and data pipeline (2026-11-17)

Source: an xhigh `/code-review` of the last 12 merged commits (#1169–#1176 plus the
discovery-skill commits), run as 5 parallel reviewers. All fixes below are bug fixes
(allowed under the step-7 feature freeze); every new trading-behavior path stays behind
its existing opt-in flag, whose default is unchanged.

Five fix agents worked on disjoint file sets; the parent session applied the settings
descriptions, one cross-file follow-up (`pipeline/advisory_inputs.py` passes `side`),
regenerated the settings census/liveness docs and ran the full offline suite.

## 1. Data fetch (#1173 partial keep, flag `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT`)
- `data/partial_results.py`: `mark_no_data()` / `no_data_snapshot()`; `close()` stops
  writes after the batch is given up on.
- Fetchers (`data_engine.py`, `data/historical_store.py::get_bars_bulk`) record symbols
  that finished empty/raised, and start nothing new once the sink is closed.
- `main_orchestrator.py::_salvage_partial`: a held/paper symbol that *finished with no
  data* no longer vetoes the salvage (a complete cycle drops it the same way); a symbol
  that did not finish still does; a benchmark (SPY) that finished empty still discards
  the batch (fail closed). New report key `required_no_data`.
- Fundamentals salvage now uses `DATA_FETCH_PARTIAL_MIN_COVERAGE` (was 0.0 → a 2/37
  batch fed ±0.707 z-scores into multifactor).
- Deterministic fetch order (benchmarks → held → rest) instead of per-process
  `set()` hash order. Flag off: exact old arguments.
- Tests: `tests/test_partial_fetch_salvage_fixes.py` (new), `tests/test_partial_fetch_on_timeout.py`.

## 2. Evaluation maths
- `evaluation_engine.py`: edge ratio is NaN when MFE/MAE is NaN or MAE < 1e-12 (was
  `mfe/1e-6` → 50 000, or 0.0); return std dev NaN with < 2 returns; same fix in
  `evaluate_portfolio`.
- Daily-bar hold window sliced by calendar day (entry day included, nothing after the
  exit day); same-day round trips now log a record; intraday path unchanged.
- Side-aware MFE/MAE (`side=` param; shorts swap); `pilots/calibration.py` and
  `pipeline/advisory_inputs.py` pass the trade side.
- `observability/trade_postmortem.py`: honest window text, side-matched excursion
  records, P&L % on the same net-of-exit-cost basis as P&L (`pnl_pct_net_exit_cost`,
  `price_return_pct`; JSON keys `realized_pnl_pct`/`mean_pnl_pct` renamed — tests were
  the only consumers), same-day clump counts every entry.

## 3. Agentic preflight / regime
- `execution/agentic_preflight.py`: under `python -m` the live `RegimeNow` came from a
  second copy of the module and failed `isinstance` → every BUY vetoed when
  `AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED`. Now accepts either copy and rebuilds it;
  other types still fail closed. The regime read runs before `now` is taken, and is
  skipped when the queue has no BUY.
- `execution/regime_explainer.py`: a disabled `regime_multiplier` module still scales
  sizing (strategy_engine reads its output regardless); the explainer now reports the
  real multiplier instead of a neutral 1.0.
- Tests: `tests/test_agentic_preflight_regime_read_cli.py` (new, exercises the `-m` path
  via runpy), `tests/test_regime_explainer.py`.

## 4. Data health, timers, dry-run
- `observability/data_health.py`: rules for sub-fetch dead-letter / partial-salvage lines
  and all paper-broker stale/fallback lines; unfinished cycles are DEGRADED (aborted) or
  UNKNOWN, never clean; unattributable plan-skip latches → UNKNOWN; queue-file staleness
  only counts in `primary` queue mode and only inside the extended-hours window; the
  kill-switch note says when it was forced by a failed macro fetch.
- `scripts/agentic_timers.py`: tz check compares offsets at now, mid-Jan and mid-Jul.
- `execution/agentic_dryrun.py`: `--inputs-from` validated before anything is created;
  a failed populate removes the sandbox.

## 5. Broker, fundamentals, discovery
- `execution/fmp_paper_broker.py`: the opt-in yfinance stale-quote fallback only prices
  position-reducing orders (closes / short covers); entries and adds keep the rejection.
  Lookup failure → not reducing (fail closed).
- `data/fundamentals_crosscheck.py`: 52/53-week filers' 16/17-week quarters accepted
  (80–126 days, with whole-chain span checks); share classes with equal counts summed;
  undated/lagging TTM rows fall back to the quarterly sum; "today" is the US/Eastern
  date; CLI exits 3 when nothing was compared.
- `data/fmp_client.py`: plan-restriction latch keyed by path + `period`, so a refused
  quarterly call no longer blocks annual calls (same on-disk format).
- `skills/discovery_skill.py`: `min_score: None` means no floor instead of a TypeError.

## Not done (design questions, left for the operator)
- 75-min queue budget vs the daemon's hourly queue rewrite (agentic_cycle).
- Dry-run "no real cycle running" guard is only checked at create/preflight/validate.
- Regime explainer `as_of` is wall-clock time; the SPY bar date is dropped inside
  `build_macro_dto`, so exposing it needs a wider change.
- Regime explainer's `build_macro_dto()` persists bars to the shared DB.

## Verification
See the PR description for the offline-suite result.
