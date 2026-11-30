# Audit fixes E: data and validation correctness - implementation plan

Branch `audit-fixes-e-data-validation`, base `origin/main` `bd10ac1d`. Six confirmed findings from the API
wiring audit; each is re-verified against current code first, then fixed minimally with a regression test
that fails on the old code (proven by restoring the origin/main file, or by a mutation for w013).

## Findings and planned fixes

1. **w133 (cache_store last bar never re-fetched).** Verify. Already fixed by audit group C (#1563, f0334):
   the delta starts at the last cached bar. Refute as open; keep the property in w214.
2. **w214 (cache_store stitches adjustment bases).** Re-fetch from 5 bars before the last cached bar;
   compare settled overlap bars (price columns, rtol 1e-6); mismatch -> discard cache, full re-fetch (a
   failed full re-fetch returns the cache and persists nothing); else merge with keep="last". List
   consumers (none in production).
3. **w336 (FMP outage cached as a hit).** `FMPProvider.get_fundamentals` returns {} when quote,
   key-metrics-TTM and ratios-TTM all failed. Shared predicate `fundamentals_payload_is_all_nan`
   used by the FMP chain, the in-memory cache (negative TTL), `_fund_disk_put` and the two HistoricalStore
   upsert guards.
4. **w318 (extract_shares one class).** dei leg via `fundamentals_crosscheck.edgar_shares` (sums classes);
   us-gaap fallback unchanged. Add `--recompute` to `scripts/backfill_edgar_fundamentals.py` so stored rows
   can be rewritten (the backfill skipped stored dates). No backfill run. Report lab usage (L8 calls it; L3
   reads EDGAR market_cap from fundamentals_history).
5. **w043 (first-day drawdown).** `cummax().clip(lower=1.0)`, keep the zero-peak guard. Tests: unit, stress
   window, harness MaxDD, CPCV mean_oos_max_dd. Report lab usage.
6. **w013 (FRED lookahead).** `FRED_DAILY_RELEASE_LAG_SESSIONS = 1` and `_asof_align_released` (one business
   day) in both builders. The signal-replay panel keeps an observation-dated map for the paper-rules
   replay (which lags itself) and feeds the lagged map to the aggregator. Perturbation tests.

## Documentation step

* `docs/known_issues/audit_group_e_data_validation_2026_11.md` + README row.
* `docs/VALIDATION_STRATEGY_FIX_LOG.md`: dated 2026-11-30 entries for w043 and w013 with re-runs recommended
  (and the w318 data note).
* `docs/signals/macro_regime.md` (names `macro_regime_pit` and `signal_replay_balanced_blend`): stale note.
* `docs/architecture/data-layer.md` (fundamentals outage, cache_store overlap, EDGAR shares) and
  `docs/architecture/validation-and-signals.md` (compute_max_drawdown).
* No CLAUDE.md change (no rule or command changed).

## Constraints

No lab file edits; no network, backfill or validation runs; tests offline; stage files explicitly.

## Gates

Targeted tests plus every test file importing a changed module; then
`.venv/bin/python scripts/local_ci.py --profile quick`.
