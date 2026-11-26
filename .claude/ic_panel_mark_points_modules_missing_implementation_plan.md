# IC panel follow-up: mark the six points modules' missing input — implementation plan

Branch `ic-panel-mark-points-modules-missing`. Follow-up to #1433 (`ic_panel_skip_placeholder_scores_*`),
asked for by the operator ("mark the six points modules' missing input too").

## Problem
`macd_momentum`, `aroon_trend`, `rsi_extremes`, `relative_strength`, `sortino_drawdown` and `edge_garch`
return score 0.0, confidence 1.0 and an empty explanation for a missing input, byte-identical to a
measured value that meets no threshold. #1433's `SignalModule.is_missing_input` hook had nothing to read,
so their placeholders still reached `signal_module_scores_daily` (dynamic-weights IC) and the module sleeves.

## Approach
Follow the existing `graham_value` / `dividend_quality` pattern: a `0pts: … not reported` module constant,
emitted only when **no** input was measured, in `compute_vectorized` and `compute` alike; `is_missing_input`
compares the explanation to it. Rejected: per-instance "missing tickers" state (as lgbm uses), because these
markers are per row and could go stale between calls on the shared registry instances.

Also: `sortino_drawdown.compute_vectorized` defaulted an absent column to a fabricated 0.0; now NaN
(score-identical: 0.0 fails both thresholds).

## Not changed
Scores (proved by a scores-only fingerprint on main vs branch), weights, settings, aggregation, execution.
Visible change: the score log gains one disclosure line per affected module.

## Tests
`tests/test_ic_panel_placeholder_scores.py` (+16: fully-missing flagged on both paths with matching
explanations, measured/partial kept, absent columns flagged). Four existing tests that pinned the old empty
explanation are updated to expect the disclosure (scores assertions unchanged).

## Docs
`docs/signals/<six>.md` Failure Modes rows; `docs/known_issues/ic_panel_placeholder_scores_2026_11.md`
follow-up section + README row; `docs/architecture/testing.md`.
