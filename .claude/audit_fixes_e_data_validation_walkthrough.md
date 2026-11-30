# Audit fixes E: data and validation correctness - walkthrough

Base `origin/main` `bd10ac1d`. Full write-up: `docs/known_issues/audit_group_e_data_validation_2026_11.md`.

## What changed, by finding

| Finding | Status | Code | Regression tests (fail on old code) |
|---|---|---|---|
| w133 | already fixed by #1563 (f0334) | none | existing `test_partial_last_bar_is_replaced_by_the_refetched_bar` |
| w214 | fixed | `cache/cache_store.py` (`HISTORY_OVERLAP_BARS`, `_history_basis_changed`) | `tests/test_cache_store.py`: delta window, basis change -> full refetch, failed refetch not persisted (3 new fail on old) + clean append / forming bar (pass on both, pin unchanged paths) |
| w336 | fixed | `data/market_data.py` (`fundamentals_payload_is_all_nan`, FMP outage -> `{}`, chain, memory TTL, disk), `data/historical_store.py` (`_fundamentals_payload_is_empty`) | `tests/test_market_data_fundamentals_outage_fallback.py` (outage -> `{}`, falls back to Yahoo, never disk-cached, negative TTL, no upsert) |
| w318 | fixed | `data/edgar_fundamentals.py::extract_shares` (dei via `edgar_shares`), `scripts/backfill_edgar_fundamentals.py --recompute` | `tests/test_edgar_fundamentals.py` (2 fail on old), `tests/test_backfill_edgar_fundamentals.py::TestRecompute` |
| w043 | fixed | `validation/stress_scenarios.py::compute_max_drawdown` | `tests/test_stress_scenarios_first_day_drawdown.py` (4 fail on old: unit, stress window, harness MaxDD, CPCV) |
| w013 | fixed | `scripts/refresh_validations.py` (`FRED_DAILY_RELEASE_LAG_SESSIONS`, `_asof_align_released`, both builders, two DTO maps in the panel) | `tests/test_refresh_validations_fred_release_lag.py` (perturbation tests; 9 fail when the lag is mutated off) |

## Judgment calls

* w133 not re-fixed; the "never persist an unclosed session" rule was not added (the inclusive re-fetch
  covers it and the method has no production caller).
* w214 compares only settled overlap bars; a fetcher that returns no overlap cannot be checked and merges
  as before (keeps the brief's "clean append path unchanged").
* w336 "all failed" = quote, key-metrics-TTM and ratios-TTM all raised `FMPUnavailable` (an empty but
  successful response is not a failure). The no-numeric predicate also guards the non-FMP path's memory
  TTL and disk write.
* w318 adds `--recompute` to the backfill: without it a re-run skips stored dates and changes nothing.
* w013 uses a one-business-day shift of each observation (Monday reads Friday) rather than a shift on the
  replay calendar, so the first decision date is not lost when the series has earlier history. The panel
  keeps an observation-dated map for the paper-rules replay, which lags it itself.

## Lab impact (no lab file edited)

L8 calls `extract_shares` (picks up the fix). L3's frozen read used EDGAR `market_cap` from
`fundamentals_history` for its multifactor control's size input (multi-class names understated) and the
harness MaxDD (first-day blind spot): disclosed. `validation/lab_stats.py::max_drawdown` has the same
unseeded peak and is not fixed here.

## Verification

See the PR body for test counts and the `local_ci.py --profile quick` table.
