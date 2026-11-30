# Audit Group B walkthrough

Each fix has a test that fails on the old code (confirmed by restoring the old source and
re-running the new tests: 25 failed there, all pass now). See the implementation plan for the
file table. Points worth reading:

- **PBO (f0733).** `ValidationReport.deployable` uses `pbo < PBO_MAX` and
  `ml/registry_io.compute_deployable` the same, so a NaN PBO fails closed in both and
  serializes to JSON null (`tests/test_pbo.py::test_nan_pbo_fails_the_deployability_gate_closed`).
  Only the multi-trial half of the finding was applied. A single-trial strategy keeps its documented
  `PBO = 0.000` single-specification convention; making that NaN would flip every
  currently-deployable single-trial strategy at the next `refresh_validations`. It is an
  operator policy decision, not changed here, and recorded in the fix log.
- **f0458 (held out of this PR, 2026-11-30: L3 starts as registered on 2026-12-01; the fix needs an L3 amendment and a re-run backtest).** Can change the L3 quality book (names with negative debt/equity lose the
  leverage advantage). Dated note appended to `docs/experiments/l3_quality.md`.
- **f0180.** Advisory text only; `Action Signal`, `Advice`, `Kelly Target`, ranges unchanged.
- **f0323 / f0209 / f0210** change paper signal behaviour; the lookahead perturbation tests
  (`tests/test_pairs_lookahead.py`, news catalyst tests) pass.
- **f0209 side effect.** The cache key is now scorer-tagged, so existing rows are never read again;
  the FinBERT cache re-warms. Two existing tests that encoded lexicon caching were updated.
