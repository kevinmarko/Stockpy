# A NaN vol-target input sized at the leverage cap (2026-11)

**Status:** Fixed (2026-11-25), latent. Found by the `sizing/` bug sweep
(`.claude/bug_sweep_sizing_2026_11_findings.md`, F2). Severity S3.

## Symptom

`sizing.vol_target.volatility_target_weight` returned `max_leverage` (2.0) instead of NaN when:

- `target_vol` was NaN: `volatility_target_weight(0.2, target_vol=nan) == 2.0`;
- `realized_vol` was a NaN that is not a Python `float` (e.g. `np.float32('nan')`): the NaN check was
  `isinstance(realized_vol, float) and math.isnan(...)`, which `np.float32` fails.

Through `cold_start_vol_target_weight` (the cold-start / post-cutover fallback behind
`StrategyEngine._raw_kelly_or_vol_target_sizing`) a NaN `settings.VOL_TARGET` therefore became a full
`KELLY_CAP` weight, `(0.2, 'vol_target_fallback(scalein=1.00,n=30,kelly_cap)')`: a fabricated size from
an undefined input (CONSTRAINT #4).

## Root cause

`max(0.0, min(max_leverage, nan))` is `max_leverage`: `min` keeps its first argument when the comparison
is False. `VOL_TARGET` is GUI-writable (`shared/env_io.ALLOWED_KEYS`) and the settings validator accepts
`"nan"`.

## Fix

`volatility_target_weight` converts `realized_vol`, `target_vol` and `max_leverage` to `float` and
returns NaN if `realized_vol` or `target_vol` is non-finite, `max_leverage` is NaN or negative, or any
is not a number. `max_leverage=+inf` keeps its old meaning, "no leverage cap". `cold_start_vol_target_weight` already maps a NaN
base weight to `(0.0, "cold_start_no_vol")`, so the fallback now sizes 0. Finite inputs, including the
documented zero-vol saturation, are unchanged. The advisory path passes literal `target_vol=0.10` /
`max_leverage=2.0`, so the Robinhood queue is unaffected.

Regression test: `tests/test_vol_target_nonfinite_inputs.py`.

## Not fixed (operator item)

Rejecting NaN/inf in the sizing settings themselves (`allow_inf_nan=False`) is left to the operator
(findings file, O1).
