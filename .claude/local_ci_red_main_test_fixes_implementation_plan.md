# local-ci red on main: forward-test clock + TF stub skip — implementation plan

Scope: test-only (no runtime/trading logic). Root-cause write-up:
`docs/known_issues/local_ci_red_on_main_test_clock_and_tf_stub_2026_11.md`.

1. Reproduce `tests/test_strategy_forward_test.py` failures at b4f943e; capture each
   sleeve's order status/error; prove clock dependency with a faked process clock.
2. Check current main (#1296 pinned NOW); remove the redundant
   `RISK_GATE_ENFORCE_MARKET_HOURS=False` override so the real gate check runs against the
   pinned clock; re-prove under several faked clocks (night, holiday, weekend, future).
3. Reproduce the TF eager-guard failure without xdist by collecting a stub-planting module
   first; replace the `importlib.util.find_spec` skip with `PathFinder.find_spec`; child
   reports `tf_installed` and the test asserts it.
3b. (Found by the first gate run) Restore the settings singleton after each test in the root
    conftest; regression test tests/test_settings_singleton_isolation.py.
4. Docs: known-issues write-up + README index row. CLAUDE.md/AGENTS.md test-isolation rule + docs/architecture/testing.md.
5. Verify: both files alone, polluted ordering, and `scripts/local_ci.py --profile pr`.
