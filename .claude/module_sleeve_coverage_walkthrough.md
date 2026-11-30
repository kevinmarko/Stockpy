# Module sleeve coverage: walkthrough

Branch `module-sleeve-coverage`. Plan: `.claude/module_sleeve_coverage_implementation_plan.md`.
Paper only: the module sleeves never count toward the freeze, Kelly, `transactions_store` or
main_pipeline's risk context (existing isolation tests green, unchanged).

## Behaviour and defaults that change (a `git pull` + daemon restart changes paper trading)

No setting or default value changed. Behaviour that changes:

- **Five more module sleeves trade on paper:** `aroon_trend`, `macd_momentum`,
  `relative_strength`, `dividend_quality`, `graham_value`. Expected trading sleeves on the
  2026-11-30 score picture: **13 of 18** (was 8) plus the control.
- Ties at the top-K cutoff keep names the sleeve already holds first (every sleeve; only exact
  ties), then the existing per-session hash.
- The module sleeves' gross cap admits new orders round-robin by rank across sleeves (was plan by
  plan, alphabetical). The forward-test sleeves keep the old order (`round_robin=False` default).
- Skip reasons are more specific; the targets file and report gain `note` / `selection_note`, the
  score payload gains `unscored`. Additive JSON keys only.
- Paper capital: 5 more sleeves × `MODULE_SLEEVE_CASH` of new exposure, still bounded by
  `MODULE_SLEEVE_MAX_ACCOUNT_FRACTION` (0.40) and the cash left after main_pipeline and the
  forward-test sleeves.

## Root cause per module

| Module | Cause | Fix |
|---|---|---|
| aroon_trend, macd_momentum, relative_strength | `select_top_k` skipped "no cross-sectional dispersion" when > K positives and max−min of the **positives** < 1e-12. Binary +1/−1 scores: all positives tie. | Market-level only when **every finite score** is the same; tied positives ranked by incumbency then `_tiebreak` hash; tie disclosed in `note`. |
| dividend_quality (+0.4 / 0 / −1), graham_value (+1 / −0.67 / −0.33) | Same rule: every positive is the same value (0.4 = 10/25; 1.0 = 15/15), 72 and 33 positives > K=5. Nothing else (no exclusion, crash or cap) was needed to explain zero trades. | Same fix. |
| forecast_alignment | Every output is the module's missing-input placeholder (`NO_USABLE_FORECAST_EXPLANATION`: missing forecast or `Forecast_30_Is_Fallback`), so `_module_score_rows` records nothing. With `FORECAST_NAIVE_GATE_ENABLED` (default True), a naive-gated forecast (no component beat naive) is flagged a fallback (`forecasting_engine.py` ~line 2987). Before #1433 the placeholders were recorded as 0.0 (hence "0 positives" on 11-20..24); after, no rows. Not a wiring bug. | Reason made visible: payload `unscored` → skip "no scores this cycle: N of N outputs were missing-input placeholders: '0pts: No usable forecast (missing or fallback); neutral'". |
| lgbm_ranker | `ml/registry.yaml` `deployable: false` (cpcv_dsr ≈ 0) → no predict, every ticker the 0.5 fallback placeholder → no rows. Honest. | `LGBMRankerSignal.unscored_reason()` ("model is not deployable per ml/registry.yaml ...", or no model / feature build / predict failed) reaches the skip reason. |
| edge_garch | Positive only for edge ratio ≥ 1.2 without extreme GARCH vol; live: 0 positives. | Not forced. `sleeve_note` appended to "no positive score this session (127 scored: 83 zero, 44 negative)". A positive name still trades (test). |
| macro_regime | Market-level overlay (RISK ON: every name the same positive score). | Skip "market-level signal: ..." + `sleeve_note`. |
| regime_multiplier | Score always 0.0 by design. | "all scores zero or unmeasured" + `sleeve_note`. |

Found on the way: `apply_gross_cap` admitted new exposure plan by plan in sorted sleeve order, so
once the cap binds, sleeves late in the alphabet (`timeseries_momentum`, `sortino_drawdown`, ...)
starve. Five more trading sleeves make that likelier; fixed with `round_robin=True`.

## Code

- `execution/module_sleeves.py`: `select_top_k` (market-level rule, incumbency tiebreak, `note`,
  `unscored_reason` / `sleeve_note` kwargs), `module_sleeve_notes()`, `_unscored_from_payload`,
  `select_all(unscored=, notes=)`, report `selection_note`, round-robin cap.
- `execution/forward_test_sleeves.py`: `apply_gross_cap(round_robin=False)`.
- `signals/base.py`: `sleeve_note`, `unscored_reason()` (placed after `compute_vectorized` so the
  `test_no_iterrows_in_core_engines` line pin at 219 is unchanged).
- `signals/{macro_regime,regime_multiplier,edge_garch}.py`: `sleeve_note`.
- `signals/lgbm_ranker.py`: `_unscored_reason` set per pre_compute branch.
- `pipeline/production_steps.py`: `_module_score_rows(dropped=)`, `_module_unscored_reasons`,
  payload `unscored`.

Scores are bit-identical: nothing in scoring reads the new attributes. Selection stays pure:
inputs are this session's scores, holdings and the session date (lookahead tests in
`tests/test_module_sleeves.py` unchanged and green; new order/perturbation tests).

## Tests

`tests/test_module_sleeve_coverage.py`, 29 tests. On origin/main: 26 failed, 3 passed (the 3 are
guards that hold either way: non-top perturbation, no `unscored` block when nothing dropped, the
forward-test cap order unchanged). On the branch: 29 passed.

## M1 (registered study)

`docs/experiments/m1_module_sleeves.md` gets a dated **PROPOSED** note: this changes the deployed
selection rule mid-study (sample from 2026-11-28). m, metric, read point and decision rule are
unchanged; the five newly trading modules start accruing trips from deployment. Needs the
operator's sign-off before merge.

## Needs the live system to confirm

- After deploy, `OUTPUT_DIR/module_sleeves/module_sleeve_targets.json`: the five sleeves have 5
  targets with a `note`; forecast_alignment / lgbm_ranker skips show the `unscored` reason.
- forecast_alignment's cause: count `Forecast_30_Gated_Naive` / `Forecast_30_Is_Fallback` True
  on a live dashboard row set (expect ~all rows).
- Whether the cap or cash binds with 13 sleeves (sleeve `skip` = "sleeve gross cap" / order
  notes "cash beyond ...").
