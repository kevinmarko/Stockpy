# Test OUTPUT_DIR isolation: walkthrough

**How it was found.** A stray `~/.stockpy_local/output/start_of_day_equity.json` held exactly 100000.0 (MockBroker's equity) at 08:09 and 10:33 ET on 2026-11-23. The daemon never wrote it: its only write that day was the real 94589.77. Today's `risk_gate_blocks.jsonl` rows carry the pinned fixture timestamps from `tests/test_strategy_forward_test.py`.

**Mechanism.**
1. The main checkout's `.env` sets `OUTPUT_DIR`.
2. `scripts/_bootstrap.py` runs `load_dotenv(override=False)`, which copies it into `os.environ`.
3. `scripts/local_ci.py` spawns pytest.
4. `conftest.py` kept an `OUTPUT_DIR` that was already set.

The MCP server's `run_platform_tests` passes its environment on the same way. Worktrees have no `.env`, so worktree runs were safe.

**Fix.** `conftest.py` now always sets `OUTPUT_DIR` to a fresh temp dir.

**Verification.**
- The probe test fails against `origin/main`'s conftest and passes on the fix.
- `make local-ci`: every selected step passed (offline 1328s).

**Clean-up note.** `risk_gate_blocks.jsonl` keeps today's fixture rows, because it is append-only. A 100000.0 start-of-day equity file, if one reappears from a run on pre-fix code, should be deleted.
