# Close the 3 open items from the 2026-11-18 data-pipeline review — 3-agent plan

## Context
PR #1185 (merged, fe48e90) fixed 15 data-pipeline bugs and left three items open, recorded in
`docs/known_issues/bar_store_adjustment_drift_and_staleness_2026_11.md` and
`docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`. The operator now asks for 3 agents
to fix them. All three are bug fixes, so the step-7 freeze allows them. No new settings flags.

1. **After-close intraday bar served silently.** Suppose a cycle stores today's bar mid-session and the
   after-close refresh then fails, or a readonly store never refreshes. The mid-session price is then
   served as the day's bar with no marker. Tests deliberately pin "not stale", because flagging it stale
   would trip the all-stale synthetic gate and block after-close cycles.
2. **Old splices are not repaired automatically.** The drift check only compares the top-up's overlap,
   which covers the last few days. Rows spliced before the fix sit deeper in history and are never
   compared. The repair script fixes them, but someone has to remember to run it.
3. **Unshifted Sahm window in the backtests.** `scripts/refresh_validations.py` has two sites using
   `ma3 - ma3.rolling(12).min()`; the live engine now uses `ma3.shift(1).rolling(12).min()`.
   - Line ~1512 is `macro_regime_pit`.
   - Line ~2187 is `signal_replay_balanced_blend`.
   - **New finding while planning:** the second site also lacks the 1-month UNRATE publication lag that
     the first site has (`unrate.shift(1)`). That is about one month of lookahead in that backtest.
   - `tests/test_validation_macro_regime.py:123` mirrors the old window.

**Facts that limit what can be run here.** This container has no FMP or FRED key, Yahoo returns 429,
and the local store is empty. FRED's no-key CSV endpoints (`fredgraph.csv`, `alfredgraph.csv`) do
answer. Using your computer from this session needs a one-time trust approval first. So:
- The harness re-runs (item 3) and any manual repair run (item 2) cannot happen here.
- I will measure what can be measured honestly: the Sahm/regime input change, from public FRED CSVs.
- You get exact commands for the rest. No validation number will be guessed (CONSTRAINT #4).

## Decisions taken (change them in your review if you disagree)
- **Item 1: disclose, don't block.**
  - A separate marker, `PARTIAL_BAR_ATTR = "partial_last_bar_date"`. It is set when the frame's last bar
    was stored before its session's 16:30 ET final cutoff and the clock is now past that cutoff.
  - The pipeline records it in `universe_funnel["partial_last_bars"]`, in `context_extras`, and logs a
    WARNING.
  - It does **not** count toward the all-stale synthetic gate, and it does not change the
    freshness-marker stamping.
  - Reason: the price is real and recent, just not final. Hiding it breaks CONSTRAINT #4. Treating it as
    stale would block after-close cycles, which is the CONSTRAINT #6 concern the tests pinned.
- **Item 2: automatic one-time deep check per symbol.** No manual run is needed.
  - Add a tiny table `price_bars_scale_check(symbol PK, version, checked_at)` and a module constant
    `_SCALE_CHECK_VERSION = 1`.
  - On a write-mode top-up for a symbol not yet checked at that version, fetch the full
    `BARS_BACKFILL_DAYS` window instead of the short top-up. It is one provider call either way; FMP
    serves a date range per request.
  - Run the existing `_adjustment_drift` over the whole overlap.
  - If it drifts, write the already-fetched full frame with `_replace_all_bars`. Otherwise upsert it.
    Either way, record the check.
  - A failed fetch or write records nothing, so it retries next time.
  - Readonly stores never check, since they can't write.
  - The repair script stays as the manual option. Bumping the version constant re-checks everything
    after any future convention change.
- **Item 3: fix both sites, including the missing publication lag at the second.** Changing both moves
  two strategies' validation numbers, so both need a harness re-run.

## Team (worktree isolation; I merge; agents write no docs except where noted; no model id in commits)
Shared rules for every agent:
- Use the venv at `/home/user/Stockpy/.venv`.
- Run tests with `-m "not network and not slow"`.
- Put new tests in uniquely named files.
- Mutation-check each fix: revert it and confirm the new tests fail.
- **Before finishing, do a code-review pass on your own diff** (correctness, CONSTRAINT #4/#6,
  lookahead) and fix what you find. Report the findings and what you fixed.

### Agent A (Sonnet): item 1, partial-bar disclosure
- **Files:**
  - `data/historical_store.py`: only the serve/mark helpers (`_mark_if_behind`, `_serve_db_bars`, a new
    `_mark_if_partial`) and the return points of `_get_bars_db_path`, including the readonly and
    no-session-elapsed branches.
  - `pipeline/production_steps.py`: next to `_collect_stale_bars`, plus the funnel block around line 860.
  - A new `tests/test_bar_store_partial_bar_disclosure.py`.
- **What to build:**
  - Read the stored `fetched_at` of the last served row using the same rule as `_bar_was_final` and
    `_past_bar_final_cutoff`. Never raise.
  - The pipeline collects the marker the same way it collects stale bars. Use a local literal pinned to
    the store constant by a test, because the import is lazy.
- **Keep:** the existing "not stale" tests stay green. The new tests cover:
  - after-close with a failed refresh → marked
  - readonly after close → marked
  - intraday → not marked
  - after a successful refresh → not marked
  - the funnel entry
  - the all-partial cycle is NOT synthetic

### Agent B (Opus): item 2, automatic one-time scale check
- **Files:**
  - `data/historical_store.py`: `_ensure_tables` DDL, the top-up branch of `_get_bars_db_path`, and new
    helpers `_scale_checked` and `_record_scale_check`. The DDL must work on SQLite and Postgres.
  - `scripts/repair_price_bars_adjustment.py`: docstring only (automatic now; manual stays for forced
    repairs).
  - A new `tests/test_bar_store_scale_check_backfill.py`.
- **Test cases:**
  - an old splice 200 rows deep gets repaired on the first top-up
  - a clean history is checked once, with no replace and no second deep fetch
  - a failed deep fetch keeps the rows and stays unchecked
  - readonly never checks
  - the version bump re-checks
  - the cold start records the check
- Run `tests/test_historical_store*.py` in full.
- Agent A and Agent B touch different regions of the same file, and I resolve any merge conflict.

### Agent C (Sonnet): item 3, Sahm window and publication lag in the backtests
- **Files:** `scripts/refresh_validations.py` (the two Sahm sites only) and
  `tests/test_validation_macro_regime.py`.
- **New test** `tests/test_refresh_validations_sahm_window_2026_11.py`:
  - On a synthetic UNRATE series, both sites equal the `macro_engine` definition.
  - The second site is publication-lagged: a perturbation of the last month leaves earlier dates
    bit-identical.
- **Impact measurement** (scratchpad only, never committed as data):
  - Fetch UNRATE, VIXCLS, T10Y2Y, BAA10Y and BAMLH0A0HYM2 from `fredgraph.csv`.
  - Run `_reconstruct_macro_regime_series` with the old and new Sahm.
  - Report the count and dates of changed regime and kill-switch days over 2005→today.
  - If the CSV fetch fails, say so; no numbers otherwise.
- **Docs** (allowed for this agent):
  - `docs/signals/macro_regime.md` (Backtest Validation) and the signal-replay doc, if one exists.
  - A dated `docs/VALIDATION_STRATEGY_FIX_LOG.md` entry with the code change and the measured input
    impact.
  - Validation results are written as "pending re-run on the operator's machine", with the exact
    commands. The old numbers are not reported as current.

## Parent (me)
1. Restart the branch `callingallships/kind-ptolemy-amk4tp` from `origin/main`; its PR merged. Merge the
   three worktree branches and resolve the `historical_store.py` merge faithfully.
2. Docs:
   - The two known-issue docs: move the three items from "open" to "fixed", with what each still needs
     from the operator.
   - `docs/architecture/data-layer.md`: the partial marker and the scale check.
   - `docs/architecture/testing.md` rows, if that is the convention.
3. Artifacts: `.claude/data_pipeline_open_items_2026_11_18_{implementation_plan,task,walkthrough}.md`.
   Also tick the last two boxes of the previous tracker on this branch, so main needs no direct push.
4. My own full-diff review, then `make local-ci` (`scripts/local_ci.py --profile pr`). Fix anything red.
5. Push, open a draft PR (template headings, the local-ci table, live-behavior notes), and subscribe.
   Then mark it ready, squash-merge once it's green, and fast-forward local main.

## Live behavior after merge (goes in the PR)
- After-close cycles whose refresh failed show `partial_last_bars` in the funnel and log a WARNING.
  Trading is unaffected.
- On the first top-up after the daemon restarts, each symbol does one full-window fetch. That is the same
  call count per symbol, but a larger response. Any symbol with an old splice is re-backfilled, with a
  WARNING. Scores for those symbols change, because their history becomes correct.
- No live trading path uses the backtest Sahm change. Only `macro_regime_pit` and
  `signal_replay_balanced_blend` validation results change, after you re-run them.

## Commands that need your machine (in the PR and the walkthrough)
```
python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 4
```
Optional, to force the repair now instead of waiting for the next top-up:
`python scripts/repair_price_bars_adjustment.py --source fmpprovider`.

## Verification
- Each agent: its targeted and new tests are green, the mutation check passes, and the self-review is
  reported.
- Parent: run the merged targeted suites. Re-run a scratch reproduction of each item against the merged
  code (a spliced DB repaired on the first top-up; an after-close failed refresh marked; Sahm parity).
  Then a full `local_ci --profile pr` run, with the table in the PR.
