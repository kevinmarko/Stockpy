# Batch review 15 fixes: implementation plan

Reviewed set: PRs #1611 (batch review 14 fixes), #1612, #1613, #1615, #1616, #1617 (the rest since #1610 were docs or settings-only).

1. Review in-session (no API credit): four Sonnet reviewers with the two lenses (defects, speed) against today's files. #1617 was split into routing and readers.
2. Verify each finding on `origin/main` 13b203c8 with a test that fails there.
3. Fix on branch `batch-review-15-fixes`:
   - br001-br005, br007 by hand.
   - br006 after the operator's method decision (4 real quarters), with a dated append-only amendment in `docs/experiments/l10_insider.md`.
   - br008-br011 (readers) and br012-br014 (routing) by two Sonnet agents to a written spec, in disjoint files; re-read every diff before commit.
4. Leave br015-br017 open as follow-ups (task cards).
5. Docs:
   - `docs/known_issues/batch_review_15_fixes_2026_12.md` with the footer, and the README row;
   - the L10 amendment;
   - the M1 note wording.

   No CLAUDE.md rule changes.
6. Gate: targeted tests plus `scripts/local_ci.py --profile quick`. Then the PR, the merge, deploy-and-verify on the Mac, and the L10 coverage pass re-run.
