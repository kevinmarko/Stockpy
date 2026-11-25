# Insider-feed stamp + sector write gate: walkthrough (2026-11-25)

Backlog B4 + B6, pipeline sweep P5 + P7. Plan: `.claude/insider_stamp_and_sector_write_gate_implementation_plan.md`.

## What changed

**P5 (insider feed).** `fetch_insider_stats` used `[]` both for "FMP has no insider quarters" and for
"the request failed". `_apply_fmp_insider` stamped `mark_insider_fetched` on any `[]`, so one outage, 429 or key
rejection stopped retries for 7 days. The fetcher now has `strict=True` (the same contract as
`fetch_earnings_rows`): `None` on failure, `[]` only for an answered-empty payload. The step stamps only `[]`. A
failure writes nothing, logs at INFO, still serves archived quarters, and is retried next cycle. A genuinely empty
symbol is still stamped, so the #1406 retry-every-cycle trade-off does not apply. A 404 counts as a failure (the
earnings precedent; FMP also uses 404 for a wrong path).

**P7 (sector-correlation write).** `run_sector_selection` gains `may_persist`, checked right before each
`record_correlations` (falsy or raising means skip). `_apply_sector_selection` returns early if the gate is already
closed and passes it through. `StrategyEvalStep` passes `lambda: should_persist(ctx)`.

## Evidence

Regression tests run against the origin/main sources (swapping back only the 3 source files):
- `test_failed_fetch_is_not_stamped_and_is_retried_next_cycle` FAILED:
  `assert '2026-11-25T21:02:48.569451+00:00' is None` (the stamp was written after a ConnectionError).
- The strict-mode tests and `TestWriteTimePersistGate` FAILED with `TypeError` (no `strict` / `may_persist`
  parameter: there was no way to gate).
With the fix: all pass.

Targeted runs (this session):
- `tests/test_production_steps*.py` (15 files) + `tests/test_sector_selection*.py` +
  `tests/test_fmp_feeds_market.py`: 266 passed.
- `tests/test_strategy_eval*.py` + `tests/test_daemon_step_timeout_abandon.py`: 102 passed.

Quick gate (`.venv/bin/python scripts/local_ci.py --profile quick`). It ran on the uncommitted tree, whose
content was later committed unchanged as the first commit of this branch:

| step | result | time |
|---|---|---|
| lint | PASS | 1.5s |
| webapp-typecheck | PASS | 29.9s |
| webapp-test | PASS | 163.0s |
| webapp-build | PASS | 28.7s |
| bandit | PASS | 18.8s |
| ml-audit | SKIPPED (no watched path changed) | 0.0s |
| ml-lookahead | SKIPPED (no watched path changed) | 0.0s |

## Defaults / real-money effect
No setting or default changed. No real-money path touched. Insider is a diagnostic column (no signal reads it).
Sector selection is behind `SECTOR_SELECTION_ENABLED` (default off).
