# A non-finite sizing ceiling disabled the clamp (2026-11)

**Status:** Fixed (2026-11-25), latent. Found by the `sizing/` bug sweep
(`.claude/bug_sweep_sizing_2026_11_findings.md`, F1). Severity S3.

## Symptom

With `MAX_POSITION_WEIGHT` or `MAX_PORTFOLIO_GROSS` set to `nan`, the ceiling stopped bounding
anything (and a negative `MAX_PORTFOLIO_GROSS` flipped every weight negative). `+inf` is not part of
the bug: it has always meant "no cap" and still does.

- `sizing.position_sizer.clamp_with_binding(0.5, nan, …)` returned `(0.5, None)`, so
  `size_position(..., max_position_weight=nan)` passed the weight through uncapped.
  `StrategyEngine._calculate_kelly_sizing_detailed`'s own clamp (`strategy_engine.py`,
  `max(0.0, min(raw, settings.MAX_POSITION_WEIGHT))`) has the same quirk, so nothing downstream
  bounded the per-name weight.
- `apply_portfolio_gross_cap(..., max_gross=nan)` returned every weight unscaled
  (`min(1.0, nan / gross)` is `1.0`), and a negative `max_gross` flipped every weight negative.

## Root cause

Python's `min`/`max` treat every NaN comparison as False: `min(v, nan)` is `v`. The value side of each
clamp was finiteness-checked; the ceiling side was not. Both keys are in `shared/env_io.ALLOWED_KEYS`
(GUI-writable), and `Settings.__pydantic_validator__.validate_assignment` (what the runtime-flags writer
uses) accepts `"nan"` and `"inf"` for them, so a typo in a settings editor reaches these functions.

## Fix

- `clamp_with_binding`: a NaN or negative ceiling (incl. `-inf`) returns `(0.0, constraint_name)` with a
  warning; `+inf` still means "no cap". This also
  covers StrategyEngine's path, because `size_position()` re-clamps through it.
- `apply_portfolio_gross_cap`: a NaN, -inf or negative `max_gross` sets every finite weight to 0.0,
  `was_capped=True`, `binding_constraint="portfolio_gross"`, `method="unusable_max_gross"`. Non-finite
  names are carried through untouched, as before. `max_gross=+inf` still means "no cap" (its existing
  arithmetic).

Finite ceilings behave exactly as before. The advisory / Robinhood queue path clamps against its own
literal `CONFIG` 5% cap, so it was never affected and does not change.

Regression test: `tests/test_position_sizer_nonfinite_ceiling.py`.

## Not fixed (operator item)

The root cause is that the sizing settings accept NaN/inf/negative values. Adding
`allow_inf_nan=False` and bounds in `settings.py` is a settings-surface change left to the operator
(findings file, O1).
