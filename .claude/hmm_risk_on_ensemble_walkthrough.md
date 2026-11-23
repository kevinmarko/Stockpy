# HMM risk-on ensemble: walkthrough

## Before and after
- **Before:** the calibrated HMM risk-on came from one fit (seed 42, about 504 days). Seed alone
  moved it by around 0.33.
- **After:** it is the mean over six fits, seeds [42, 1, 2] × windows [504, 730].
- **What reads it:** paper sizing (`size_down`), the RISK ON downgrade, the RECESSION agreement and
  the `hmm_regime` veto.

## How a reading is formed
1. `MacroEngine._ensemble_calibration` fits each member on the last *w* calendar days of SPY and
   macro, using the same completed-session feature frame.
2. A member whose window isn't covered (allowing 7 days of tolerance) is excluded as
   `insufficient_history`.
3. A member that raises is excluded as `error: ...`.
4. `regime.hmm_regime.combine_calibrated` averages P(bull), P(sideways) and P(bear) over the usable
   members. Usable means finite readings and labels that are not ambiguous.
5. Below ceil(n/2) usable members there is no reading (fail closed, `labels_ambiguous=True`).
6. The label is the argmax of the averaged probability mass.

The raw path (`raw_risk_on_probability`, flag off) is unchanged: it is the single seed-42 detector.

## Replay and validation
- `build_pit_hmm_ensemble_series` runs one cached replay per member and combines each cell with the
  same function.
- `paper_rules_family` records `E = ensemble_id(...)`.
- The validation owner treats a missing `E` as `s42|w504`. After the merge, main_pipeline reads as
  unvalidated until the family is re-run (paper trading is unaffected).

## Changed defaults
- `HMM_ENSEMBLE_SEEDS=[42,1,2]` and `HMM_ENSEMBLE_WINDOW_DAYS=[504,730]` (new; on).
- Rollback: `[42]` / `[504]`.

## Evidence
2007–2026 replay with BAA10Y, T = 64, floor 0.03, on 3,507 common days:

| | sizing Sharpe | sizing MaxDD | veto flips/yr |
|---|---|---|---|
| single fit | 0.555 | −14.3% | 7.8 |
| ensemble | 0.660 | −12.3% | 5.2 |

Block mode gets worse (it is off by default). In this study no credit input sized slightly better;
the credit default is not changed here.
