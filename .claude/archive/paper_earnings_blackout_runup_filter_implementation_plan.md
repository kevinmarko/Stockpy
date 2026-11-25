# Plan: paper-path earnings blackout + 20-day run-up filter (both opt-in, default off)

_Approved by the operator 2026-11-20 (feature-freeze OK for both flags, default off). Track 2 of the original plan (open known issues) ships in separate PRs._

## Context
`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md` diagnoses why the
`main_pipeline` paper book loses money. The write-up lists five options:

- **Options 1, 2 and 4 are already built** on `main`, all default off:
  - the calibrated HMM regime measure (#1227);
  - the daily entry cap, sector cap and ATR stop (#1224);
  - a point-in-time replay to measure them (#1228), whose real runs are pending on the operator's Mac.
- **Two options remain:**
  - **Option 5 (earnings blackout):** ASML, TSM and MPC, three of the five worst losers, were held
    through earnings. The paper path has no blackout; the agentic preflight does.
  - **Option 3 (penalize extension):** the 20-day run-up before entry correlated −0.66 with each
    trade's result (n=23). Entries scoring ≥ 90 averaged −12.2%.

The operator approved building both under the feature freeze (2026-11-20). They ship **default off**:
with both set to 0, today's orders are byte-identical. The run-up filter is also added to the PR C
replay as pre-registered variants, so the operator's single pending validation run measures it
alongside the rest. Turning either flag on stays the operator's decision, after the measurement.

## Design (verified against the code)
#1224's rules live in `main_orchestrator._execute_broker_orders` (≈:1050–1201) and the pure
helpers in `execution/paper_entry_rules.py`. That code path is already:
- paper-ledger-only (FMPPaperBroker);
- limited to `main_pipeline` positions;
- behind the synthetic-data gate (`BrokerExecutionStep` returns early on a synthetic cycle).

The new filters plug into the same per-row chain, after the cooldown and before
`entry_budget.check()`. A filtered BUY is skipped before `_submit_and_log`, so it never uses a cap
slot and never changes a size, and exits always still run. Skips are counted into the existing
`entry_skips` summary log line.

### A. Earnings blackout — `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS: int = 0` (ge 0, le 30)
- **Window:** a BUY is withheld when `0 ≤ (event_date − today_ET).days ≤ N`, the same test as
  `execution/agentic_preflight.py` (≈:1739). Calendar days, US/Eastern.
- **Data:** the `earnings_events` table, refreshed earlier in the same cycle by
  `_apply_fmp_earnings` (`pipeline/production_steps.py:2234`). A scheduled date is public, so
  reading it is not lookahead.
  - Not the row's `Days_To_Earnings` column: it uses `event_date > as_of`, so a report due today is
    invisible, and it is NaN both when the read failed and when no date is listed.
  - Not `get_earnings_events`: it returns `[]` on a failure, the same as "no rows".
- **New strict reader:** `HistoricalStore.next_earnings_by_symbol(symbols, on_or_after)` returns
  `{SYM: {"next_date": str|None, "fetched_at": str|None}}`.
  - It is one read-only SQL statement and raises on a DB error.
  - The `1900-01-01` no-data sentinel counts as "checked, none listed".
  - A symbol with no rows at all is absent from the result.
- **Missing data fails closed,** matching the preflight and #1224. The operator turns this on to
  avoid earnings, so an unknown date must not pass silently.

  | Case | Behavior |
  |---|---|
  | Store read raises | Every new BUY withheld this cycle (`earnings_date_unavailable`); exits still run |
  | Symbol absent, or `fetched_at` older than `EARNINGS_MAX_FETCH_AGE_HOURS = 72` (a named constant) | That BUY withheld |
  | Fresh fetch with no future date (sentinel or past dates only; ETFs land here) | Allowed, counted as `earnings_none_listed` |
  | `FMP_EARNINGS_ENABLED=False` while the blackout is on | One WARNING naming the cause; BUYs withheld as stale |

- **Reason strings:** reuse the preflight constants `EARNINGS_WITHIN_BLACKOUT` and
  `EARNINGS_DATE_UNAVAILABLE`.

### B. Run-up filter — `PAPER_PIPELINE_MAX_RUNUP_20D: float = 0.0` (ge 0, le 2, finite)
- **Measure:** the dashboard row's existing `ROC_20 = Close.shift(1)/Close.shift(21) − 1`
  (`processing_engine.py:285`). It is the write-up's own measure, already causal, already covered
  by `tests/test_processing_engine_lookahead.py`, and needs no new read.
  - Not SMA_50: it includes the latest bar and has a `0` fallback, which would be a made-up value.
- **Rule:** a BUY is withheld when `ROC_20 > max` (`runup_20d_above_max`); an equal value passes.
  NaN, a missing column, a non-numeric value or infinity → withheld as `runup_20d_unavailable`,
  never treated as 0.
- **Shape:** a hard skip, not a re-rank, so it composes with #1224's Kelly-Target ranking without
  touching it.

### Shared plumbing (same as #1224)
- `settings.py` fields next to `PAPER_PIPELINE_ATR_STOP_MULTIPLE`.
- `shared/env_io.py` `ALLOWED_KEYS`.
- `settings_keysets.py` `SAFETY_CRITICAL_KEY_REASONS` → `DANGEROUS_KEYS` (typed confirmation).
- `webapp/src/api/mock.ts` tunables fixture.
- The `entry_gate_on` condition (`main_orchestrator.py:1065`) includes both new settings.
- Pure helpers `earnings_blackout_reason(...)` and `runup_reason(row, max)` plus the `SKIP_*`
  constants in `execution/paper_entry_rules.py`. The earnings read is a pre-loop block shaped like
  the cooldown block (`:1123-1137`).

### C. Replay the run-up filter (PR C, pre-registration: no results exist yet)
- `validation/paper_rules_replay.py`:
  - `VariantSpec.max_runup_20d: float = 0.0`;
  - a `ReplayMarket` run-up computed from closes up to decision day *i* (fill at t+1);
  - filtered in the candidate loop after the cooldown, with `skipped_runup` /
    `skipped_runup_unavailable` counters.
- Two new variants, built in `scripts/refresh_validations.py::_compute_paper_rules_family`:
  - **V0X** = V0 + run-up ≤ 0.10;
  - **V3RX** = V3R + run-up ≤ 0.10.
  - The threshold is fixed up front and documented as a convention, not fitted to the 23 trades.
- `N_VARIANTS` goes from 7 to 9 and `EFFECTIVE_TRIALS` from 12 to 14, so DSR deflates for every
  variant. This is honest multiple-testing accounting.
- **The earnings blackout is NOT replayed.** No point-in-time source of *scheduled* earnings dates
  back to 2005 exists: FMP returns realized report dates, and `earnings_events` is forward-fetched
  and not PIT-safe. It is stated plainly as unvalidated, to be measured forward on the paper ledger.

## Tests (each fails on today's code)
In `tests/test_paper_entry_rules.py`:
1. **Golden default-off test:** both settings at 0 (with `raising=True`, so it fails while the fields
   are missing) and the `HistoricalStore` read monkeypatched to raise give an identical order list,
   on both the inline and queue paths.
2. Both settings default to 0, are in `DANGEROUS_KEYS` and `ALLOWED_KEYS`, and need typed confirmation.
3. Earnings window boundaries at day −1, 0, N and N+1.
4. Symbol absent or stale → withheld; store raises → all BUYs withheld while RISK REDUCE still sells.
5. Sentinel or past-only rows → allowed and counted.
6. Run-up: `>` withheld, `==` allowed; NaN, missing, string or infinite → `runup_20d_unavailable`.
7. A filtered BUY doesn't use a daily-cap or sector slot; the next candidate takes it.

Elsewhere:
- `next_earnings_by_symbol`: sentinel handling and raise-on-DB-error, with a `tmp_path` DB
  (`tests/test_historical_store.py`).
- `tests/test_paper_rules_replay.py`:
  - a lookahead perturbation: mutating closes after day *i* leaves day *i*'s run-up, decisions and
    skips identical;
  - `max_runup_20d=0` is identical to V0;
  - the new counters;
  - `N_VARIANTS == 9` and `EFFECTIVE_TRIALS == 14`.
- `tests/test_refresh_validations.py`: the registry contains the `paper_rules_v0x_*` and
  `paper_rules_v3rx_*` entries.
- Each new test is run against the reverted source to confirm it fails there.

## Documentation
- `docs/RUNBOOK.md` §3.19: both settings, the reason strings, rollback steps, and the
  `FMP_EARNINGS_ENABLED` dependency.
- The known-issue write-up: an Options 3 and 5 status line.
- `docs/architecture/execution.md`, `validation-and-signals.md` and `testing.md`.
- `docs/signals/regime_multiplier.md` (variant table) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`
  (pre-registration note).
- `.claude/regime_adaptive_pr_c_pit_validation_task.md`: add V0X/V3RX to the run command and the
  "record" checklist.
- The stale "n_trials=6" comment in `refresh_validations.py`.
- Regenerated settings liveness and census artifacts.
- `.claude/paper_earnings_blackout_runup_filter_{implementation_plan,task,walkthrough}.md`.

## Delegation
Two independent halves run on separate subagents, with the model inherited:
1. the live-path filters (settings, store reader, rules, orchestrator wiring, their tests);
2. the replay variants (`paper_rules_replay.py`, `refresh_validations.py`, their tests).

I integrate the two, review the full diff, and run verification.

## Verification
1. The targeted suites:
   - `test_paper_entry_rules.py`, `test_execute_broker_orders.py`, `test_historical_store.py`;
   - `test_paper_rules_replay.py`, `test_refresh_validations.py`;
   - the settings census, liveness and reference suites, and `test_pilots_api_tunables.py`.
2. Revert check: each new test fails on `origin/main` source.
3. **Behavioral proof of default-off:** run `_execute_broker_orders` on a fixed dashboard with both
   flags at 0, before and after the change, and confirm a byte-identical intent list.
4. A small offline replay smoke run (synthetic panel, the existing test fixtures) for V0X/V3RX,
   confirming non-empty, distinct results.
5. Webapp typecheck plus vitest for the `mock.ts` fixture.
6. `make local-ci ARGS="--profile pr"`, with the table in the PR. Then draft PR, merge and sync.

No flag is turned on anywhere, the live runtime-flags store is untouched, and the real PR C runs
remain the operator's to do on the Mac.

---

