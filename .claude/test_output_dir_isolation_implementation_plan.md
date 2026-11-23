# Test OUTPUT_DIR isolation: always override (plan)

**Problem.** The root `conftest.py` redirected `OUTPUT_DIR` to a temp dir only when it was not already set. The main checkout's `.env` sets `OUTPUT_DIR`. `scripts/_bootstrap.py` loads `.env` into `os.environ`, so `make local-ci` run from the main checkout handed pytest the real path. On 2026-11-23 tests wrote a $100,000 `start_of_day_equity.json`, which made the daily-loss limit read a 5.4% loss. They also wrote fixture rows into `risk_gate_blocks.jsonl`.

**Change.** Always set `OUTPUT_DIR` to a fresh temp dir, as `LOCAL_DATA_ROOT` already is.

**Tests.** A subprocess probe starts pytest with `OUTPUT_DIR` set and asserts the inner run never sees it. A second test asserts `settings.OUTPUT_DIR` is a `stockpy_test_output_*` temp dir.

**Docs.**
- `CLAUDE.md`/`AGENTS.md` test-isolation paragraph.
- `docs/known_issues/output_dir_test_contamination_2026_10.md`, new recurrence section.
- `docs/architecture/testing.md`.
