# Regime-adaptive PR C: real runs to do (task checklist)

The operator schedules these. Run them from the MAIN checkout (`/Users/kevinlee/Stockpy-live`), so
its `.env` (FMP key, `BARS_BACKFILL_DAYS=400`, HMM settings) and the shared `LOCAL_DATA_ROOT` apply.
**Run nothing else heavy at the same time** (16 GB machine; concurrent FMP use also drops tickers,
see the FMP rate-limit memory).

## Before

- [x] PR C merged; `git -C /Users/kevinlee/Stockpy-live merge --ff-only origin/main` done.
- [x] No other `refresh_validations` run or test suite running.
- [x] Daemon may stay up (it shares the FMP limiter); prefer outside market hours.

## Run (one process, one invocation, so the score panel and simulation are built once)

```bash
cd /Users/kevinlee/Stockpy-live
caffeinate -i .venv/bin/python -m scripts.refresh_validations \
  --strategies signal_replay_balanced_blend,paper_rules_family,paper_rules_v0_hmm_raw,paper_rules_v1_hmm_calibrated,paper_rules_v2_caps,paper_rules_v3_caps_stop,paper_rules_v3r_raw_caps_stop,paper_rules_v0x_hmm_raw_runup,paper_rules_v3rx_raw_caps_stop_runup,paper_rules_naive_sma200_vix,paper_rules_no_regime \
  --start 2005-01-01 --workers 1 --json 2>&1 | tee ~/.stockpy_local/logs/pr_c_paper_rules_$(date +%Y%m%d).log
```

`signal_replay_balanced_blend` is included only because it shares the panel (a free refresh).
Estimated cost (not measured at full size): the 100-name x ~5,000-date aggregate replay dominates,
roughly 20-60 min; the point-in-time HMM about 5-10 min on first run (cached after under
`~/.stockpy_local/cache/pit_hmm/`); the nine simulations and ten harness runs a few minutes
(V0X and V3RX, the run-up filter, were added 2026-11-20 after the 7-variant result: not strictly pre-registered). Peak
RAM should stay well under 2 GB.

## After: check before trusting

- [x] Every entry's `universe_coverage.coverage_pct` is ~1.0 (else re-run alone).
- [x] `reports/paper_rules_family_paper_rules_diagnostics.json`: `pit_hmm.readings_ok`,
      `first_reading` (~mid-2005), `replay_span` (~2007..today), `errors` empty or explained.
- [x] V1 calibration: record the whole grid and `calibration_test`. If `passed` is false, V1/V2/V3
      ran on the shipped defaults (T = 1, k = 1, w = 0.5): write plainly that the calibrated risk
      score was NOT shown to be monotone with forward SPY drawdowns. Never pick a cell by hand.
- [x] Record V3R vs V0 (PR B's caps + stop alone, no calibration flag) and V3 vs V2.
- [x] Cite `paper_rules_family` and `selection_and_dsr` (12-trial DSRs, harness-selected variant);
- [ ] Next run (post-result addendum, 2026-11-20): record V0X vs V0 and V3RX vs V3R (the 20-day
      run-up filter, ROC_20 > 0.10 skipped, fixed in the plan before the 7-variant result was seen but
      added after it), with each variant's `skipped_runup` / `skipped_runup_unavailable` counters,
      and cite the 9-trial `paper_rules_family` and 14-trial DSRs as a second, stricter test. The
      7-trial PASS stays the published verdict. The earnings blackout is not replayed: say so.
      a single-variant entry's `deployable` is NOT authoritative.
- [x] Record V1-V3 from 2025-01-01 (out of sample for the calibration) next to the full period.
- [x] Record the FRED-lag sensitivity (`macro_lag_sensitivity`: V0 and N at lag 0 / 2 vs 1).
- [x] Compare `buy_signals_per_day_mean` with live dashboards (~15-29 BUYs/cycle) before trusting
      the entry rate.
- [x] Survivorship: today's capped S&P 500 slice back to 2005, long-only, inflates absolute results
      (NONE most); write the verdict on relative comparisons. The ledger credits no dividends
      while replay prices are dividend-adjusted (returns overstated by about the yield).

## After: document (both places, same numbers)

- [x] `docs/signals/regime_multiplier.md` -> Backtest Validation: replace the TODO with the table
      (PBO, DSR, net Sharpe, MaxDD per variant; the family's PBO/DSR as the multiple-testing verdict;
      per-variant DSR is single-trial), the calibration grid, deltas vs V0 (exposure, entries/day,
      flips/yr, relabel rate, ambiguous rate) and the four windows with coverage.
- [x] `docs/VALIDATION_STRATEGY_FIX_LOG.md` -> the 2026-11-20 `paper_rules_*` entry: same table.
- [x] Verdict: if V0/V1 do not beat N, say so and recommend N or no veto. If every variant fails the
      gate, record an honest FAIL (no threshold change).
- [x] Then the operator decides on `HMM_REGIME_CALIBRATION_ENABLED` and PR B's cap/stop flags.

## Outcome (2026-11-20)

- First real run (12:17 ET) void: the PIT HMM's single warm EM chain locked into a degenerate fit
  (raw "bear", P(bull)=0 every date 2006-2026). Fixed on `pit-hmm-cold-refit` (cold refits by
  default, regression test), re-run 12:35-12:50 ET, coverage 101/101, no errors.
- Family PASS (PBO 0.111, DSR 1.000, Sharpe 0.858, MaxDD 11.0%; selected V3). Calibration test
  passed at T=1, k=1. Replay BUY rate 38.5/day vs ~15-29 per live cycle (disclosed).
- Results documented in both places; verdict and flip guidance in the docs and the operator note.
- [ ] After the 9-variant run, the operator decides on `PAPER_PIPELINE_MAX_RUNUP_20D`.
