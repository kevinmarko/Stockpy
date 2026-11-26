# Signals sweep leftovers (P2, P3, P4, P6) — implementation plan

Branch `signals-sweep-leftovers`, from `origin/main` @ 13d461e. Operator-approved brief (coordinating
session, 2026-11-25); no plan mode. Source: `.claude/bug_sweep_signals_2026_11_findings.md` rows P2,
P3, P4, P6; builds on #1431 (registry per-module isolation) and #1433 (`is_missing_input`).

## Hard limits
- Nothing real-money; no signal weights; no change to any module's score on VALID inputs. Proof: a
  valid-input fixture, sha256 of `aggregate_vectorized` (+ per-row `aggregate`, the multifactor
  context and `score_document` over a grid) before and after.

## Re-confirmed on main (13d461e)
All four are still present (lines: credibility.py:164, multifactor.py:177/197, aggregator.py:647).
P6 also exists in `aggregate_vectorized` (aggregator.py:847): fixed the same way so both paths agree.

## Changes
1. **P4 `signals/credibility.py::score_document`** — check the composite is finite before the
   clamp; a non-finite composite (NaN followers → NaN authority, or a NaN LLM verdict) gets
   `_MIN_CREDIBILITY_WEIGHT` (no boost), logged. Sub-scores keep their NaN (honest audit row).
2. **P2 `signals/multifactor.py::pre_compute`** — duplicate `Symbol`s: keep the first occurrence
   (`drop_duplicates(keep="first")`), log WARNING with the duplicated symbols; everyone else scores.
3. **P3 same function** — a NaN `Market Cap` is no longer `fillna(0) < threshold` "microcap". It is
   its own "unknown market cap" bucket: still excluded from the cross-sectional population (so no
   size tilt and no change to other names' z-scores), entry flags `excluded_unknown_market_cap=True`,
   `excluded_microcap=False`; `compute()` explains "market cap not reported" and `is_missing_input`
   flags it. Score on that row stays 0.0 (it was 0.0 as "microcap"); only the label/flag changes.
   Scoring it on value/quality/low-vol alone is left as an operator decision (a missing cap is often
   a tiny name).
4. **P6 `signals/aggregator.py`** — new `_regime_gate_or_none` helper: a raising
   `is_active_in_regime` is logged at WARNING and the module is left out (same as an inactive
   module, like #1431), with a `WARNING:` line in that ticker's warnings. Used by `aggregate()` and
   `aggregate_vectorized()`.

## Tests (fail on main, pass after)
`tests/test_signals_sweep_leftovers.py`: P4 NaN followers / NaN LLM → min weight; P2 duplicate
symbol → no raise, first row kept, others scored; P3 NaN cap → unknown flag, not microcap, missing
input; P6 raising gate → aggregate and aggregate_vectorized return, module excluded, warning line.
Update `tests/test_advisory_inputs_multifactor_precompute.py` NODATA assertion (it pinned the label).

## Docs
- `docs/known_issues/signals_sweep_leftovers_2026_11.md` (one write-up, four sections) + README row.
- Findings file: P2/P3/P4/P6 status → fixed. `docs/signals/multifactor.md` if it mentions the
  microcap fillna rule.

## Verify
Signal/aggregator/registry/strategy-engine tests, `tests/test_no_iterrows_in_core_engines.py`, then
`.venv/bin/python scripts/local_ci.py --profile quick`; regenerate `docs/settings_*` if stale.
Draft PR, not merged.
