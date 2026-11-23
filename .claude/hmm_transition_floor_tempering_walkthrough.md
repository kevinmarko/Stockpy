# HMM transition floor + tempering — walkthrough

## Problem
The calibrated HMM risk-on measure read 0.0 live on 2026-11-23 (P(bull) = 1.6e-87). It feeds the
regime sizing multiplier, the RISK ON downgrade, the RECESSION kill-switch agreement and the risk
gate's `hmm_regime` BUY veto, so a saturated value zeroes sizing and vetoes every BUY.

## Causes (measured)
1. Evidence inflation: four of five features are persistent levels (lag-1 rho 0.903–0.996), so the
   forward filter counts each day as ~20–450 independent observations.
2. A near-absorbing fitted transition matrix: once committed, emission tempering alone cannot move
   the filter (T=64 alone still saturated 21% of days).

## Change
- `filtered_posteriors(..., transition_floor=eps)` uses `A' = (1-eps)A + eps/n` on a copy.
- Defaults: T = 64, eps = 0.03. eps = 0 is bit-identical to the old path.
- The PIT replay and the go-live validation owner carry the floor, so a validated cell without `F`
  reads as floor 0 (an honest mismatch until `paper_rules_family` is re-validated).

## Evidence (walk-forward, 497 sessions from 2024-11-20, 473 scored)
| T, floor | saturated | log-loss | block rate |
|---|---|---|---|
| 1, 0 | 90% | 1.087 | 18.6% |
| 64, 0.03 | 1.1% | 0.779 | 14.8% |

Constant 0.5 scores 0.693: the reading ranks stress but is not a calibrated probability. Live
(fit as of 2026-11-20): risk-on 5.2e-8 → 0.379.

## Paper behavior changes (defaults changed)
BUYs are sized at about 0.38 of full instead of 0; the `hmm_regime` veto and the RECESSION
agreement do not fire at today's reading. Rollback: `HMM_CALIBRATION_TEMPERATURE=1`,
`HMM_CALIBRATION_TRANSITION_FLOOR=0`.

## Open
- The veto's value is unproven (blocked days were followed by higher SPY returns; one episode).
- The PR C calibration test has never passed at any cell.
