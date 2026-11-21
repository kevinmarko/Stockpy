# Regime-adaptive paper strategy: operator flip note (2026-11-20)

**Update 2026-11-21:** everything below is now ON by default (operator: features ship on): entry cap 3,
sector cap 2, 2.5 x ATR stop and calibration. The earnings blackout and the 20-day run-up filter
stay 0 (off) by operator decision 2026-11-21 (see `docs/signals/regime_multiplier.md`). The "Recommended order" below is kept for history; "Rollback" still applies
(set a value to 0 / false in the settings screen or runtime-flags store). The numbers are
backtest measurements (point-in-time replay, 2007-2026, today's 101-name S&P 500 slice, so
absolute results are survivorship-inflated); they are not a forecast and not a promise of profit.
Full tables: `docs/signals/regime_multiplier.md` -> Backtest Validation.

## What the validation measured

| Variant (flags) | Sharpe 2007-26 | MaxDD 2007-26 | Sharpe 2025+ | Entries/day max |
|---|---|---|---|---|
| Today (all off) = V0 | 0.761 | 17.6% | 0.954 | 27 |
| Caps + stop, no calibration = V3R | 0.695 | 14.9% | 1.009 | 3 |
| Calibration only = V1 | 0.769 | 22.8% | 0.388 | 27 |
| Calibration + caps = V2 | 0.811 | 16.1% | 0.345 | 3 |
| Calibration + caps + stop = V3 | 0.856 | 18.0% | 0.588 | 3 |

The 7-variant family passes the deployability gate (PBO 0.111, DSR 1.000; the harness selects V3).
Differences between variants are small next to the measured FRED-timing swing (up to 0.13 Sharpe),
and the full-period ranking does not hold from 2025 on.

## Recommended order

1. **Caps and stop first, calibration off** (V3R). These only restrict: no 15-order days, at most
   2 positions per sector, losers cut at 2.5 x ATR. Measured: the shallowest drawdown in every
   stress window (2018Q4, 2020, 2022, 2025) and the best 2025+ Sharpe, at a lower full-period
   Sharpe than today (0.695 vs 0.761). The October-style lock-out stays (the raw gate blocks
   about 63% of days).
   - `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3`
   - `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2`
   - `PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5` (re-entry cooldown `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=5`, already the default)
2. **Then, optionally, calibration** (V3): `HMM_REGIME_CALIBRATION_ENABLED=true` (a DANGEROUS key:
   typed confirmation). It ends the lock-out (gate blocked 35% of days instead of 63%) and is the
   best full-period variant, but it was worse than V3R from 2025 on. Leave
   `HMM_CALIBRATION_TEMPERATURE=1.0`, `HMM_CALIBRATION_SMOOTHING_SESSIONS=1`,
   `HMM_SIDEWAYS_RISK_WEIGHT=0.5` (the cell the calibration test chose).

**Never enable calibration without the caps.** Alone it raised the drawdown from 17.6% to 22.8%
and did worst from 2025 on. Today the HMM reads a real correction ("bear"), so even with
calibration on, the gate should keep blocking buys until it clears.

## What to watch (daily, first two weeks)

- `python scripts/feature_freeze_status.py`: entries per day (never above 3), sector spread,
  `stop_atr` closes and their P&L, the `quality.entry_runup` block.
- `OUTPUT_DIR/risk_gate_blocks.jsonl`: how often the HMM gate blocks.
- With calibration on: `OUTPUT_DIR/hmm_regime_calibration.json` (raw vs calibrated reading,
  `labels_ambiguous`; the replay saw ambiguous labels on about 9.5% of days, which sizes to zero).

## Rollback

Reset each flag to its default (caps 0, stop 0.0, calibration false) in the settings screen or
the runtime-flags store. The daemon re-reads runtime flags on its next wake when
`RUNTIME_FLAGS_REFRESH_ENABLED` is on; otherwise restart it.

## Snapshot with the calibration flag on

The snapshot's `hmm_risk_on_probability` shows the calibrated value when the flag is on. The raw
P(bull) is published beside it as `hmm_raw_risk_on_probability`, and `hmm_data_as_of` is the
calibrated session date (`calibrated_as_of`). Both keys appear only with the flag on. (This was the
follow-up of PR #1227, done in PR #1237, merged 2026-11-20.)
