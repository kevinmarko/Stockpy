# Audit script review fixes: implementation plan

Follow-up to #1158/#1159 (`scripts/audit_synthetic_data_leftovers.py` and the root `conftest.py`
`LOCAL_DATA_ROOT` redirect). A `/code-review high` pass found 10 issues. This plan fixes all of them with
minimal edits. Nothing here touches trading, sizing, signals or execution; `db_config.py` gains one pure
helper.

## Audit script (`scripts/audit_synthetic_data_leftovers.py`)
1. Stream each log line by line, with a bytes prefilter on `OrchestratorDaemon started`. This drops the
   50 MB tail cap, which threw away the oldest (pre-gate) start lines of the 465 MB `stack_daemon.log`.
2. Also scan the MAIN checkout's `output/` when running from a git worktree (`_main_checkout_root` reads
   the worktree's `.git` file). The stack service writes `stack_daemon.log` there.
3. Cap audit: a cycle_id that is not an ISO timestamp is a test row (the daemon writes only isoformat),
   not "plausible real".
4. Cap audit: a cycle with fewer than `--min-cycle-rows` (default 10) rows is a likely test row. On the
   live DB, daemon cycles have 26+ rows and leaked ones 1-4. The report shows counts per reason.
5. Replace `_sqlite_path` with a shared `db_config.sqlite_file_path`, which
   `scripts/cleanup_symbol_rating_test_rows.py` now uses as well.

## Root `conftest.py`
6. Correct the comment: the `LOCAL_DATA_ROOT` redirect does not cover `runtime_flags.DEFAULT_STORE_PATH`
   (hardcoded `~/.stockpy_local`) or an explicit `DATABASE_URL`. Add the runtime-flags store
   (`INVESTYO_RUNTIME_FLAGS_PATH`) to the session baseline.
7. Remove each process's temp `LOCAL_DATA_ROOT` at exit (`atexit` + `shutil.rmtree`).
8. Trim the session baseline to what the env redirect does not already give: the cap-audit and RLHF DB
   URLs, plus the runtime-flags store. Drop the PIT, sync-report and rate-limit redirects and their
   imports.

## Tests
9. `TestModuleScopedFixturesAreIsolated` compares against the field's coded default root, not the
   redirected `settings.LOCAL_DATA_ROOT`. Add tests for the new cap-audit rules, a start line at the head
   of a long log and the worktree lookup. Revert the now-unneeded `test_sentiment_sources.py` override
   clear.

## Documentation
10. `docs/known_issues/synthetic_data_gate_keyless_cycle_2026_10.md`: the new heuristics, log streaming,
    worktree scan, and what the redirect does not cover. `CLAUDE.md`/`AGENTS.md` need no change: the
    session-baseline rule they state still holds.

## Verification
Targeted tests, `make ci`, then `make local-ci`. Also a read-only audit run against real data from a
worktree.
