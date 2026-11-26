# IC panel follow-up: mark points modules' missing input — walkthrough

Branch `ic-panel-mark-points-modules-missing`, follow-up to #1433. Plan:
`.claude/ic_panel_mark_points_modules_missing_implementation_plan.md`.

## Why these six needed a different marker
For `macd_momentum`, `aroon_trend`, `rsi_extremes`, `relative_strength`, `sortino_drawdown` and
`edge_garch`, a missing input produced score 0.0, confidence 1.0 and an empty explanation. A measured value
that meets no threshold (RSI 50, Sortino 1.0 with drawdown −10%) produced the exact same output. #1433's
hook can only read the output, so there was nothing to match.

## What changed
- Each module has a `…_NOT_REPORTED_EXPLANATION` constant, emitted only when **no** input was measured,
  on both scoring paths, and an `is_missing_input` that compares against it. This is the pattern
  `graham_value` / `dividend_quality` already used.
- Partial input stays silent and is kept: one of Sortino/drawdown, or one of edge/GARCH. A measured partial
  reading is a real score.
- `macd_momentum` has two lines: no Aroon Oscillator (MACD is gated on it), and no MACD line/signal.
- `edge_garch` treats an edge ratio <= 0 as unusable, matching the module's own `> 0.0` test.
- `sortino_drawdown.compute_vectorized` no longer reads an absent column as a fabricated 0.0. It reads NaN,
  which is score-identical.

## Evidence
- Scores-only fingerprint (final score plus each module's score and confidence) over a fixture universe
  with fully-missing, partial and measured rows: `39910b48…` on `main` and on the branch.
- Regression tests: on untouched `main`, 13 of the 16 new tests fail; the 3 "partial is kept" guards pass
  there by design. With the change, all 31 tests in the file pass.
- Four existing tests pinned the empty explanation. They now expect the disclosure; their score assertions
  are unchanged.
- 70 targeted files, 1660 passed. Quick local-ci gate passed (table in the PR).

## Visible effect
An affected ticker's score log gains one `0pts: … not reported` line per module. Scores, actions and
Score_Components don't move. From the next daemon restart, the panel and the module sleeves stop
recording these placeholders.

## Second commit: graham_value / forecast_alignment with no usable price
Also asked for by the operator. `graham_value` with a positive Graham number but a NaN price, and
`forecast_alignment` with a NaN or 0 price, scored a silent 0.0. They now disclose it
(`PRICE_UNAVAILABLE_EXPLANATION`, `NO_USABLE_PRICE_EXPLANATION`) on both paths, and `is_missing_input`
matches either line. `forecast_alignment`'s vectorized path read absent price columns as 0.0; now NaN.
- Scores-only fingerprint over NaN-price, zero-price and absent-column frames: `c4e0068c…` before and after.
- 5 new tests (36 in the file). On the previous commit, the 4 price-placeholder tests fail and the guard
  for Graham's existing branches passes; with the change all 36 pass.
- Not changed: the existing divergence on a **negative** price (the vectorized path excludes it, the scalar
  path compares it), and graham's `$50.0` vs `$50.00` text formatting between paths.
