# Regime-adaptive PR C: real runs to do (task checklist)

The operator schedules these. Run them from the MAIN checkout (`/Users/kevinlee/Stockpy-live`), so
its `.env` (FMP key, `BARS_BACKFILL_DAYS=400`, HMM settings) and the shared `LOCAL_DATA_ROOT` apply.
**Run nothing else heavy at the same time** (16 GB machine; concurrent FMP use also drops tickers,
see the FMP rate-limit memory).

## Before

- [ ] PR C merged; `git -C /Users/kevinlee/Stockpy-live merge --ff-only origin/main` done.
- [ ] No other `refresh_validations` run or test suite running.
- [ ] Daemon may stay up (it shares the FMP limiter); prefer outside market hours.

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
(V0X and V3RX, the run-up filter, were added 2026-11-20 before any run: still pre-registered). Peak
RAM should stay well under 2 GB.

## After: check before trusting

- [ ] Every entry's `universe_coverage.coverage_pct` is ~1.0 (else re-run alone).
- [ ] `reports/paper_rules_family_paper_rules_diagnostics.json`: `pit_hmm.readings_ok`,
      `first_reading` (~mid-2005), `replay_span` (~2007..today), `errors` empty or explained.
- [ ] V1 calibration: record the whole grid and `calibration_test`. If `passed` is false, V1/V2/V3
      ran on the shipped defaults (T = 1, k = 1, w = 0.5): write plainly that the calibrated risk
      score was NOT shown to be monotone with forward SPY drawdowns. Never pick a cell by hand.
- [ ] Record V3R vs V0 (PR B's caps + stop alone, no calibration flag) and V3 vs V2.
- [ ] Record V0X vs V0 and V3RX vs V3R: the 20-day run-up filter (ROC_20 > 0.10 skipped, a
      pre-declared convention, not fitted to the 23 live trades), alone and on top of the caps +
      stop, with each variant's `skipped_runup` / `skipped_runup_unavailable` counters. The earnings
      blackout is not replayed (no point-in-time scheduled-earnings source): say so.
- [ ] Cite `paper_rules_family` (n_trials = 9) and `selection_and_dsr` (14-trial DSRs,
      harness-selected variant);
      a single-variant entry's `deployable` is NOT authoritative.
- [ ] Record V1-V3 from 2025-01-01 (out of sample for the calibration) next to the full period.
- [ ] Record the FRED-lag sensitivity (`macro_lag_sensitivity`: V0 and N at lag 0 / 2 vs 1).
- [ ] Compare `buy_signals_per_day_mean` with live dashboards (~15-29 BUYs/cycle) before trusting
      the entry rate.
- [ ] Survivorship: today's capped S&P 500 slice back to 2005, long-only, inflates absolute results
      (NONE most); write the verdict on relative comparisons. The ledger credits no dividends
      while replay prices are dividend-adjusted (returns overstated by about the yield).

## After: document (both places, same numbers)

- [ ] `docs/signals/regime_multiplier.md` -> Backtest Validation: replace the TODO with the table
      (PBO, DSR, net Sharpe, MaxDD per variant; the family's PBO/DSR as the multiple-testing verdict;
      per-variant DSR is single-trial), the calibration grid, deltas vs V0 (exposure, entries/day,
      flips/yr, relabel rate, ambiguous rate) and the four windows with coverage.
- [ ] `docs/VALIDATION_STRATEGY_FIX_LOG.md` -> the 2026-11-20 `paper_rules_*` entry: same table.
- [ ] Verdict: if V0/V1 do not beat N, say so and recommend N or no veto. If every variant fails the
      gate, record an honest FAIL (no threshold change).
- [ ] Then the operator decides on `HMM_REGIME_CALIBRATION_ENABLED`, PR B's cap/stop flags and
      `PAPER_PIPELINE_MAX_RUNUP_20D`.
