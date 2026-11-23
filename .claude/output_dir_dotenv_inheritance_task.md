# Task: stop test runs writing into the live OUTPUT_DIR via an inherited .env value

- [x] Root-cause the Mac preflight's `heartbeat_fresh` FAIL (daemon.json pid 22579, port 1, 1.6 ms lifetime)
- [x] conftest: keep an inherited `OUTPUT_DIR` only when it is a `stockpy_test_output_*` dir
- [x] Fix `test_control_api_teardown_runs_even_if_terminal_write_raises` (patch `os.replace`, own temp dir)
- [x] Regression tests in `tests/test_output_dir_test_isolation.py` (fail on old conftest, pass on new)
- [x] Reproduce old vs new against a scratch "live" dir
- [x] Docs: known-issue write-up + README row, CLAUDE.md/AGENTS.md, docs/architecture/testing.md
- [ ] local-ci, PR, merge
- [ ] Operator: restart the daemon when convenient so it rewrites daemon.json
