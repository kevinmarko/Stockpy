# L10 insider coverage pass: implementation plan (2026-12-01)

Scope: the coverage-only pass of `docs/experiments/l10_insider.md` ("Order of work", step 2). No returns.
Tier: lab runner code, so a branch and PR (`l10-insider-coverage`); not pushed by this session.

1. `validation/lab_insider.py` (new, pure pandas): export read and SHA-256 check, junk filter in the
   registered order, quarter and rebalance-day arithmetic, sparsity rule, the two flags, by-year tables,
   fetch-date distribution, quarter-omission check, STOP rule. Reads only `total_purchases`/`total_sales`.
2. `scripts/lab_backtest.py`: `l10_universe`, `run_l10_coverage`, `insider_coverage_lines`, `--study l10`,
   `--insider-export`, `--insider-export-sha256`. `l10` joins `STUDIES`/`COVERAGE_STUDIES` but not
   `COVERAGE_ONLY_STUDIES` (the scheduler's sets stay as they were); without `--coverage-only` it exits 1.
3. `tests/test_lab_l10_coverage.py` (new): junk-filter order, sentinel, PIT perturbation, sparsity, both
   flags incl. the own median, hash refusal, STOP, runner shape, source/AST guards that no return is read.
4. Docs (this step is part of the deliverable): dated note appended to `docs/experiments/l10_insider.md`
   (readings fixed before any data, sector/size/momentum measures, what is unchanged), `lab_README.md`
   dated note, `docs/RUNBOOK.md` §5.1d (the Mac command). CLAUDE.md, architecture docs and the registry
   are untouched: no rule or top-level fact changed.
5. Verification: `tests/test_lab*.py`, `tests/test_claude_artifact_naming.py`, the lab scoreboard and
   bar-store runner tests, with `-n 4`.
