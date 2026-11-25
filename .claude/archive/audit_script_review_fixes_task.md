# Audit script review fixes: task tracker

- [x] Stream logs; drop the 50 MB tail cap (review finding 1, 9)
- [x] Scan the main checkout's `output/` from a worktree (finding 2)
- [x] Non-timestamp cycle ids counted as test rows (finding 3)
- [x] Small cycles (< `--min-cycle-rows`) counted as test rows (finding 4)
- [x] Fix the vacuous real-root check in `TestModuleScopedFixturesAreIsolated` (finding 5)
- [x] Correct the conftest comment; runtime-flags store in the session baseline (finding 6)
- [x] Remove per-process temp `LOCAL_DATA_ROOT` at exit (finding 7)
- [x] Trim the session baseline to DB URLs + runtime-flags store (finding 8)
- [x] Shared `db_config.sqlite_file_path` (finding 10)
- [x] Known-issues doc updated
- [x] Targeted tests, `make ci`, `make local-ci`
