# HMM credit input with a long history — walkthrough

## Problem
The HMM's credit feature used the ICE BofA HY OAS (`BAMLH0A0HYM2`). FRED serves only ~3 years of
it (store starts 2023-09-30), so the PIT HMM replay read on 10.8% of 2007–2026 sessions (first
2024-04-19). Every HMM variant of `paper_rules_family` was validated on ~2.5 calm years.

## Change
- `settings.HMM_CREDIT_SPREAD_SERIES` (default `BAA10Y`, Moody's Baa − 10y, FRED from 1986).
  Changed default: the live credit input moves from HY OAS to Baa−10y.
- `macro_engine.compute_hmm_risk_on_probability` fetches that series; the calibration record /
  sidecar carries `credit_input` (`regime/hmm_regime.py::credit_input_id`: series id or `"none"`).
- `validation/pit_hmm_regime.py`: `PitHmmConfig.credit_spread_series`, in the cache key (v4).
- `scripts/refresh_validations.py`: the paper_rules_family replay uses the shipped default series
  and records it in the calibration cell as `C`.
- `execution/validation_owner.py::_calibration_mismatch`: `C` vs the live input. Missing `C`
  (older runs) counts as HY, so an old run reads as a mismatch against the new default. Unreadable
  live values fail closed.

## Evidence (scratch replay 2007–2026, T=64, floor 0.03)
| input | coverage | gated Sharpe/MaxDD | sized Sharpe/MaxDD |
|---|---|---|---|
| HY OAS | 10.8% | n/a | n/a |
| none | 90.7% | 0.68 / −29.7% | 0.79 / −17.1% |
| BAA10Y | 92.5% | 0.69 / −21.1% | 0.65 / −19.0% |

HY vs BAA10Y: level corr 0.40, 21-day-change corr 0.67. Neither input dominates; the post-merge
`paper_rules_family` re-run decides. If BAA10Y scores worse than no credit input, that is reported
and a default flip is proposed rather than tuned silently.

## Effect until re-validated
The go-live preflight reports main_pipeline unvalidated (cell `C` missing → HY ≠ live BAA10Y) until
`paper_rules_family` is re-run. Paper trading is unaffected.

## Rollback
`HMM_CREDIT_SPREAD_SERIES=BAMLH0A0HYM2` (Tunables → Regime Model, or the runtime flags store).
