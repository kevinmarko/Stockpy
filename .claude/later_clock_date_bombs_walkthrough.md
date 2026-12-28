# Later-clock date bombs: walkthrough (2026-12-27)

Test-only change; the request was the whole plan, so there is no separate plan or task file.

Nine tests pinned their data or an `as_of`/`today` argument while the code under test still read the wall clock. Each now
pins that second clock too. No assertion changed and no product code changed. Causes, onset dates and how to repeat the
run: `docs/known_issues/nightly_platform_and_timing_tests_2026_11.md`, "nine more date bombs".

Verified: the six touched test files (379 tests) pass on the real clock and with the process clock moved
(`time-machine`) to 2027-03-16, 2027-11-10, 2028-01-03 and 2030-06-14.
