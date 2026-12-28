# Later-clock date bombs: walkthrough (2026-12-27)

Test-only change; the request was the whole plan, so there is no separate plan or task file.

Nine tests pinned their data or an `as_of`/`today` argument while the code under test still read the wall clock. Each now
pins that second clock too. Unpinned `rpt.main()` calls also leaked a frozen study read into later tests
(found in review); both files that call it now pin the date and use their own `OUTPUT_DIR`. No assertion changed and no product code changed. Causes, onset dates and how to repeat the
run: `docs/known_issues/nightly_platform_and_timing_tests_2026_11.md`, "nine more date bombs".

Verified: the files that mention the rule study pass with the process clock moved (`time-machine`) to 2027-05-26 and
2028-01-03. The PR body has the final results.
