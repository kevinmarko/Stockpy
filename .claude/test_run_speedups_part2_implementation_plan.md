# Test run speedups, part 2: implementation plan (approved by the operator, 2026-12-26)

Finish the speed findings left after #1793 (items 2 and 6 to 11 of the test audit). Rule: no check is
dropped or weakened, each change is measured, and one that does not pay for itself is not made.

| Item | Change |
|---|---|
| 2 | Reuse identical GARCH fits in the two lab files that run the whole pipeline, opt-in per fixture |
| 6 | `tmp_path` with a random suffix in the root conftest |
| 7 | `ml-lookahead` in the `quick` profile only; `pr` covers its files through `offline` and `slow` |
| 8 | In-process `main()` with stubbed steps; the subprocess end-to-end run marked `slow` |
| 10 | One shared panel build in `test_lab_ml_ranker.py` (test side only) |
| 9, 11 | Measure first |

**Documentation:** `docs/architecture/testing.md`, the step table in `scripts/local_ci.py`.
