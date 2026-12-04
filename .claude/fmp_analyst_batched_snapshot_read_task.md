# Task tracker: FMP analyst batched snapshot read (batch review 22 br006)

- [x] Read CLAUDE.md performance and fail-closed rules; read `_apply_fmp_analyst`, `analyst_latest_status`, `get_analyst_snapshot`, the `analyst_history` DDL (PK `(symbol, as_of)`).
- [x] Plan reviewed and approved (`.claude/fmp_analyst_batched_snapshot_read_implementation_plan.md`).
- [x] `HistoricalStore.analyst_latest_snapshots` (chunked at 500, `get_analyst_snapshot`'s shape, `{}` on failure).
- [x] `_read_final_analyst_snapshots` + final loop reads once after the upserts, per-symbol fallback.
- [x] Tests: `tests/test_fmp_analyst_batched_snapshot_read_2026_12.py` (17), mutation-checked.
- [x] Docs: batch 22 doc (br006 row, counts, footer), testing index, stampede known-issue pointer.
- [x] `scripts/local_ci.py --profile quick` green (webapp steps re-run after `npm ci`), plus `/verify`: ruff and `make ci` (26399 passed, exit 0 on the re-run).
- [ ] Commit, push `goteamgo/affectionate-mayer-kxiag5`, draft PR, subscribe to PR activity.
- [ ] Merge: left to the operator (the PR is a draft).
