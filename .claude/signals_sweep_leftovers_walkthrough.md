# Signals sweep leftovers (P2, P3, P4, P6) — walkthrough

## What was wrong, and what changed

| # | File | Bug | Fix |
|---|------|-----|-----|
| P4 | `signals/credibility.py::score_document` | `max(MIN, min(MAX, nan))` is `MAX`: a NaN composite (NaN followers or NaN LLM verdict) got weight 1.0 | finiteness check first; non-finite → floor `_MIN_CREDIBILITY_WEIGHT` (0.1), WARNING; NaN sub-score kept in the record |
| P2 | `signals/multifactor.py::pre_compute` | duplicate `Symbol` → `bool(Series)` → `ValueError`; since #1431 the module scored nobody that cycle | `duplicated(keep="first")` rows dropped and logged; everyone else scores |
| P3 | same | `fillna(0.0) < threshold` labelled an unreported cap "microcap" | own bucket `excluded_unknown_market_cap`; still excluded (no size tilt, peers unchanged); explanation "Market cap not reported for …"; `is_missing_input` flags it; non-numeric caps coerced to NaN |
| P6 | `signals/aggregator.py` `aggregate()` and `aggregate_vectorized()` | `is_active_in_regime` raising crashed aggregation | `_regime_gate` helper: raise → module left out like an inactive one, WARNING log, per-ticker warning line; both paths agree |

## Why P3 keeps the score at 0.0
Scoring an unknown-cap name on value/quality/low-vol would change its score and (if it joined the
population) everyone's z-scores. An unreported cap is often a tiny name — exactly what the microcap
rule excludes — so that is left as an operator decision.

## Proof scores on valid inputs did not move
Scratch fixture (12 names, every column the modules read, two macro regimes): `run_pre_compute` →
`aggregate_vectorized` + per-row `aggregate`, and `score_document` over a 648-case valid grid. Same
sha256 on `origin/main` (clean worktree) and the branch:
- aggregate output `e8d89f4b7a586becc0e312a1bc5e59891016fd5a10632807ecd3e27056fe7317`
- multifactor context, original keys `0e86cb8f94049cb71ec8bcf77d492ebcb3d3623aac4b04a77f12e1a586e03b19`
- credibility `4a81c32aed7c209b6e1d2bd441cb71f301cbb0ad265e662a9d51e7d13aebfa40`
(The first attempt hashed the whole multifactor dict, which differs by the new
`excluded_unknown_market_cap: False` key — a new field, not a score change; the split hash isolates it.)

## Tests
`tests/test_signals_sweep_leftovers.py`: 13 tests, 10 fail on main, 3 invariant guards pass on both.
`tests/test_advisory_inputs_multifactor_precompute.py`: the NODATA assertion pinned the old
"microcap" flag; it now asserts the unknown-cap flag.

## Docs
`docs/known_issues/signals_sweep_leftovers_2026_11.md` + README row; `docs/signals/multifactor.md`
(microcap section); findings file follow-ups; `signals/base.py` `SignalContext` docstring.

## Verification
- `tests/test_signals_sweep_leftovers.py` 13 passed (10 fail on main).
- Full suite on the branch: 21,279 passed, 43 failed/errored. The same 43 ids rerun on a clean
  `origin/main` worktree: 41 fail there too (all network: yfinance/Wikipedia 403 through this
  container's proxy). The other 2 were this branch's: the `signals/base.py` allowlisted
  `.apply(axis=1)` moved a line (docstring rewrapped back), and `docs/settings_liveness.json` line
  numbers (regenerated). Both pass now (102 passed).
- `local_ci.py --profile quick` on de57e28: lint, webapp-typecheck, webapp-test, webapp-build,
  bandit PASS; ml-audit / ml-lookahead SKIPPED (no watched path changed).

## Review follow-ups (parent review on #1460), added as new commits
1. `_score_humanity`: a non-finite cadence is unmeasured (0.7, like `None`), not humanity 0.0 /
   `is_bot=True`. Reachable only from an all-NaT batch (pandas' max/min skip a single NaT; I first
   claimed one NaT was enough, and the test showed otherwise).
2. Duplicate `Symbol`: keep the row with the most measured inputs (`Market Cap` + raw factor
   columns), earliest on a tie; kept rows stay in original order.
3. The unknown-cap explanation is a `DETAIL:` line (like microcap), not `WARNING:`;
   `is_missing_input` still flags it.
7 new tests; 5 fail on the pre-review head 16e31310 (2 are invariant guards). Fixture sha256
unchanged.
