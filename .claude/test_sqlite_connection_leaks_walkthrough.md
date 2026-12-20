# Test SQLite connection leaks: walkthrough (2026-12-20)

**Trigger.** The 12-19 nightly failed once:
`test_forecast_rebuild_f1.py::...::test_c_without_a_counts_test_duplicates`, with
`unable to open database file`. It passed 3/3 alone. The operator asked for an investigation.

**How it was found.**
1. The Mac's launchd soft open-file limit is 256 (`launchctl limit maxfiles`), and nothing raises it.
2. A per-test fd-count pytest plugin, run on the offline suite with 2 workers, showed one worker peaking
   at 246, inside the same class.
3. Run alone, the class climbed 13 → 156.
4. A direct check showed the seeding helper leaving 41 handles open: `ledger.db` ×21 and `-wal` ×20.
   The helper used `with sqlite3.connect(db) as conn:`, which commits but never closes.

**Change.**
- All 148 bare sites in `tests/` (36 files) now use `with closing(sqlite3.connect(...)) as conn, conn:`.
- `from contextlib import closing` goes next to every `import sqlite3`. Four imports were unused and
  were removed, so lint matches main's baseline exactly.
- New AST guard: `tests/test_sqlite_connection_closed_guard.py`.

**Proof.**
- The class stays flat at 13 open files after the fix.
- The 36 changed files: 1337 passed.
- The guard flags main's version of the file and passes on the fixed tree.

**Docs.**
- `docs/known_issues/nightly_sqlite_fd_leak_2026_12.md`, with its row in the README.
- `docs/architecture/testing.md` entry.

**Left to the operator:** raising the nightly plist's `NumberOfFiles` limit, as defence in depth.
