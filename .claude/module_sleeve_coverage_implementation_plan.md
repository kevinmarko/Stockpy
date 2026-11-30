# Module sleeve coverage: implementation plan

Branch `module-sleeve-coverage`. Paper only (module sleeves); no real-money,
Robinhood, queue or Kelly effect.

## Problem (live, 2026-11-30)
Only 8 of the 18 module sleeves (`execution/module_sleeves.py`) ever traded.

| Module | Latest-day n / zero / pos / neg / unique | Root cause |
|---|---|---|
| aroon_trend, macd_momentum, relative_strength | binary +1/-1 | `select_top_k` "no dispersion" rule compared the positives only: > K tied positives -> skipped |
| dividend_quality | 121/24/72/25/3 (+0.4/0/-1) | same rule (all positives = 0.4) |
| graham_value | 122/0/33/89/3 (+1/-0.67/-0.33) | same rule (all positives = 1.0) |
| forecast_alignment | no rows recently | every output a missing-input placeholder (missing / fallback forecast; with the naive gate on, gate-admits-nothing marks the forecast a fallback). Honest, not wiring. Reason was invisible. |
| lgbm_ranker | no rows | model `deployable: false` in `ml/registry.yaml` -> 0.5 fallback placeholders. Honest. Reason invisible. |
| edge_garch | never positive | risk penalty in practice (positive only for edge >= 1.2 without extreme vol) |
| macro_regime, regime_multiplier | market-level / always 0 | overlays, not pickers |

## Changes
1. `select_top_k`: market-level only when every finite score is the same
   (and > K positives). Tied positives are ranked; ties: held (non-expired)
   names first, then `_tiebreak` hash. Disclose a cutoff tie in
   `ModuleSelection.note` (persisted in the targets file, `selection_note`
   in the report). "No positive" reason carries zero/negative counts.
2. `SignalModule.sleeve_note` (class attr) for macro_regime,
   regime_multiplier, edge_garch, appended to skip reasons; never changes a
   selection.
3. `SignalModule.unscored_reason()` (lgbm_ranker implements it);
   `_module_score_rows(dropped=)` counts dropped rows;
   `_module_unscored_reasons` -> payload `"unscored"`; sleeves report
   "no scores this cycle: <reason>".
4. `apply_gross_cap(round_robin=True)` for module sleeves (found while
   checking cash/cap causes: plan-by-plan admission starves sleeves sorting
   last once more sleeves trade).

## Tests (written first)
`tests/test_module_sleeve_coverage.py` (fails on origin/main: 26 of 29).

## Documentation
- `execution/module_sleeves.py` docstring
- `docs/architecture/execution.md` module-sleeve entry
- `docs/signals/{aroon_trend,macd_momentum,relative_strength,dividend_quality,graham_value,edge_garch,macro_regime,regime_multiplier,forecast_alignment,lgbm_ranker}.md`
- `docs/experiments/m1_module_sleeves.md`: dated PROPOSED note (M1 is
  registered; needs operator sign-off)
- walkthrough + task tracker
