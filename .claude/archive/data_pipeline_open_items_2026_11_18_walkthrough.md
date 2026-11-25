# Walkthrough — data-pipeline open items (2026-11-18, follow-up to #1185)

Plan: `.claude/data_pipeline_open_items_2026_11_18_implementation_plan.md`.
Tracker: `.claude/data_pipeline_open_items_2026_11_18_task.md`.

PR #1185 fixed 15 data-pipeline bugs and left three items open. Three agents (one git worktree each)
closed them; the parent merged, fixed two integration gaps, and wrote the docs.

## 1. After-close mid-session bar (Agent A, Sonnet)
**Problem.** A write-mode store refreshes a last bar stored before 16:30 ET. If that refresh failed
after the close, or the store is readonly (it never refreshes), the mid-session price was served as the
day's bar with no marker. It could not be marked *stale*: an all-stale cycle runs as synthetic, so a
failed after-close refresh everywhere would block the cycle.

**Fix.** A separate marker, `data/historical_store.py::PARTIAL_BAR_ATTR` (`"partial_last_bar_date"`),
set by `HistoricalStore._mark_if_partial` on every DB-served return of `_get_bars_db_path` when the last
row's stored `fetched_at` was not final (`_bar_was_final`) and `now_et` is past that bar date's cutoff.
One SELECT under the lock; any error leaves the frame unmarked. `pipeline/production_steps.py`:
`_collect_partial_bars` → `universe_funnel["partial_last_bars"]`, `context_extras["data_fetch_partial_bars"]`,
a WARNING. Never synthetic, not counted as stale.

**Parent change on top (26bf0ba).** The agent left the freshness marker stamped (the plan said not to
touch it). That would let the daemon's interval gate skip the next pull, leaving the snapshot in place
for `DATA_FRESHNESS_TTL_SECONDS`. Partial bars now leave it unstamped, like stale bars, so the next cycle
re-pulls and the store replaces the snapshot with the final bar. Test changed accordingly plus a control
(a clean cycle still stamps).

Tests: `tests/test_bar_store_partial_bar_disclosure.py` (17). Mutation: making the helper a no-op fails 7.

## 2. Old splices (Agent B, Opus)
**Problem.** The drift check only compares the top-up's few-day overlap; splices stored before #1185 sit
deeper and were never seen. Only a manual run of `scripts/repair_price_bars_adjustment.py` fixed them.

**Fix.** Table `price_bars_scale_check(symbol PK, version, checked_at)`, `_SCALE_CHECK_VERSION = 1`. On a
write-mode top-up of an unrecorded symbol, the one provider call is sized by `_scale_check_bars` (NYSE
sessions since the first stored bar + 5, at least `BARS_BACKFILL_DAYS`), the existing `_adjustment_drift`
runs over the whole overlap, and a breach replaces the rows with the frame already fetched. Success
records the check; failures keep the rows and retry; readonly never checks; cold starts record.

**Agent decision (accepted).** Replace-all, but fetch the whole stored span: several readers use 750+
calendar days (`evaluation_engine`, `pilots/calibration.py`, `forecasting/forecast_tracker.py`), so a
504-bar replace would delete history, and a range-only replace would leave an old-scale edge.

**Parent changes on top (fb85cf0).** (a) The agent flagged that the existing drift re-backfill from #1185
also replaces all rows from a 504-bar fetch, cutting long histories on every new split: it now uses
`_scale_check_bars` too (new test; mutation-checked: reverting it fails the test). (b) The new deep-check
repair return was the one DB-served return without `_mark_if_partial` (the two agents worked in
parallel); wrapped for consistency. It cannot fire there in practice: a replace re-stamps every row.

Tests: `tests/test_bar_store_scale_check_backfill.py` (17 incl. the parent's). One existing test seeded
rows directly and now records the check first (`test_incremental_delta_only`). Mutation: forcing the deep
check off fails 7.

## 3. Backtest Sahm window (Agent C, Sonnet)
**Problem.** `scripts/refresh_validations.py` computed Sahm as `ma3 - ma3.rolling(12).min()` at two sites
(window includes the current month: understated while unemployment rises, never negative). New finding:
the `signal_replay_balanced_blend` site also had no UNRATE publication lag (about a month of lookahead).

**Fix.** One helper, `_sahm_from_unrate` (lag → 3-month MA → minus the previous 12 months' minimum), used
at both sites. Tests: `tests/test_refresh_validations_sahm_window_2026_11.py` (15: hand-computed
definition, equality with the live engine and its fallback, perturbation, both call sites, AST guard).

**Measured input impact** (FRED public CSV, 2026-11-18, 2005-01-01..2026-11-17): `macro_regime_pit`
regime differs on 44 business days (RISK ON → RECESSION, 2010-06 and 2021-04), kill switch on 66 more days
(2021-04, 2024-08, 2024-10); signal-replay Sahm crosses 0.5 differently on 154 days. Parent spot-check from
the same CSV: 2021-04-01 old 0.0 / new 2.4 (6.233 − the 2020-04 MA 3.833), matching the report.

**Not a change, but worth knowing:** FRED has no 2025-10 UNRATE (unpublished), which blanks the backtest
Sahm from 2025-11 through 2026-10 under both formulas, so the last year of `macro_regime_pit` reconstructs
as `market_regime=None`. Same as the live fallback (fails closed until about 2027-01).

**Validation numbers: pending.** This container has no FMP/FRED key and Yahoo is rate-limited, so the
harness was not run. `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18 entry) and
`docs/signals/macro_regime.md` say the recorded numbers predate the fix and give the command:

```
python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 4
```

## Docs
`docs/known_issues/bar_store_adjustment_drift_and_staleness_2026_11.md` (Follow-up section),
`docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`, `docs/known_issues/README.md` rows,
`docs/architecture/data-layer.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md`, `docs/signals/macro_regime.md`.

## Still open
- A transient DB read error in `latest_bar_date()` looks like a cold start (unconfirmed, from #1185).
- `execution/macro_snapshot.py`'s SAHMREALTIME cache read may always be empty (unverified, from #1185).
- The two harness re-runs above.
