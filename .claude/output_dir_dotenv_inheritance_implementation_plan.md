# Plan: tests never inherit the live OUTPUT_DIR (2026-11-23)

Test-only change: the conftest, one daemon test and one isolation test, plus docs. This is in the
low-risk tier, but it goes through a PR so the local-ci table is recorded.

1. **`conftest.py`:** keep an inherited `OUTPUT_DIR` only when it is a `stockpy_test_output_*` dir
   (the xdist controller's). Replace any other value with a fresh temp dir.
2. **`tests/test_orchestrator_daemon.py`:** make the "terminal write raises" test really fail the
   write by patching `os.replace` in `reporting.atomic_write`. Give it its own `OUTPUT_DIR`, and
   assert that no `daemon.json` is left behind.
3. **`tests/test_output_dir_test_isolation.py`:** add a child-process test of the conftest rule
   covering both the replace case and the keep case.
4. **Docs:**
   - the known-issue write-up and its README row;
   - the `CLAUDE.md`/`AGENTS.md` test-isolation sentence;
   - `docs/architecture/testing.md`.
5. **Verify:**
   - targeted tests;
   - a revert check: the new test fails on the old conftest;
   - an old-vs-new reproduction against a scratch "live" dir;
   - `make local-ci ARGS="--profile pr"`.

Defaults changed by a `git pull`: none.
