# FMP bar store PR 2b: task tracker

Plan: `.claude/fmp_bar_store_implementation_plan.md` (revision 3 + binding revision 3a). Walkthrough:
`.claude/fmp_bar_store_pr2b_walkthrough.md`.

## Phase 1 (new code only, no conflict with PR 2a)
- [x] `data/eod_bar_store.py`: storage, locks, `ensure` (cold, history floor from strict pages, backward extension + seam,
      `need_ohlc`, top-up rules 1/2, allowance, truncation, weekly audit, outage stop), offline reads,
      manifest, `run_job` (estimate, admit, ensure, close), `load_frames`, CLI (`import-pickle`, `status`,
      `seed`, `audit`)
- [x] `db_config.resolve_eod_bar_store_url`; `_fmp_bars_payload_to_df(missing_volume=...)`
- [x] `EOD_BAR_STORE_ENABLED` (settings, `ALLOWED_KEYS`, `.env.example`)
- [x] conftest isolation (per test + session baseline); process-cache registry
- [x] tests: store, import, lookahead, manifest (fake FMP + fake PR 2a ledger)

## Phase 2 (callers)
- [x] `scripts/lab_backtest.py`: `store_bars`, `BarsUnavailable`, exit 75, atomic snapshot, `--force`,
      hashes in the read's `data` block; `fmp_fetch_bars` removed
- [x] `scripts/lab_sleeve_build.py`: store by default, manifest gate, hashes in targets and universe snapshots
- [x] `scripts/lab_scheduler.py`: one snapshot per family
- [x] `scripts/refresh_validations.py`: store (`need_ohlc`), fail closed, `bars_served_through`, `--force`
- [x] `validation/harness.py`: offline SPY read, no yfinance tier while the store is on
- [x] `ml/forecast_backfill.py`: store, no strike and no yfinance on a refusal
- [x] guard test and job-runner behaviour test
- [x] docs: FMP_INTEGRATION §14, data-layer, testing, RUNBOOK §3.35, known issue, lab notes,
      VALIDATION_STRATEGY_FIX_LOG, CLAUDE.md/AGENTS.md line

## On rebase onto PR 2a
- [ ] confirm `data.fmp_usage.admit(name, [(symbol, bytes)], refetch_allowance_mb=, force=)` and the job's
      `admitted` / `close()`; adjust `_admit_job` only
- [ ] confirm `historical_eod_full_range(..., strict=True, job=)`; adjust `_fetch_eod_rows` only
- [ ] resolve the `admit()` wrapping 2a added in `lab_backtest`, `refresh_validations`, `forecast_backfill`
      (the store now owns admission for those paths)
