# EDGAR backfill: report "no SEC data" apart from errors (plan)

**Problem.** `scripts/backfill_edgar_fundamentals.py` ends with
`Backfill complete: ... N errored.`, where N counts every `_process_one` result
with a non-None reason, including `no_cik` (no SEC company id: ETFs, most foreign
ADRs) and `no_facts` (companyfacts empty, e.g. a 20-F/IFRS filer). The nightly
run of 2026-12-08 reported "5 errored" for DIV, SDIV, SRET (ETFs), NTDOY (ADR) and
IBN (20-F filer): none of them a failure, and the line named none of them.

**Change.** Summary line only. `NO_SEC_DATA_REASONS = {"no_cik", "no_facts"}`;
the closing line becomes
`..., K without SEC company data (A, B), E errored (X).`. The per-ticker
`(symbol, n_written, n_skipped, reason)` tuple, the exit code, the rows written
and the MCP `trigger_edgar_backfill` path are unchanged.

**Tests.** `tests/test_backfill_edgar_fundamentals.py::TestRunSummarySeparatesNoSecDataFromErrors`
(fails on main: 2 failures).

**Docs.** No architecture doc describes this line; the PR body and this plan are
the record. No settings or defaults change.
