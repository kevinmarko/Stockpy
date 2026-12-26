# Tests that could not fail: implementation plan (approved by the operator, 2026-12-26)

**Problem.** The test audit found tests that pass whatever the code does: loops over an empty frame or
list, asserts behind an `if` that was never true, a swallowed exception, a file path that does not exist,
and many acceptance tests that asserted on values they built themselves.

**Design.** Keep every test and requirement number; make each one call the application, and assert what
the code actually does. Then break the code one way at a time and require each rewritten test to fail at
least once. No production code changes.

**Documentation:** `docs/architecture/testing.md`.
