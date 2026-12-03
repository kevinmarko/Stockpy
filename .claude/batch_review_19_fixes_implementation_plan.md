# Batch review 19 fixes: implementation plan (2026-12-03)

Reviewed set: #1635, #1636, #1637, #1639, #1640. Seven findings (br001-br007); br001 fixed in #1640, br002 closed
by design, br003/br004/br007 no change, br005 and br006 fixed here.

## Changes
1. br005: add a regression-pin test in `tests/test_lab_sleeves.py` (cut cycle leaves the status file not done,
   attempts incremented; a later cycle finishes). Passes on current main by design.
2. br006: `execution/lab_sleeves.py` no-plan skip text states that the cut happened and N names have no quote.
   Behavior unchanged; the existing prelude test asserts the new text.

## Documentation update step
`docs/known_issues/batch_review_19_fixes_2026_12.md` (new) and its README row at the top.
`CLAUDE.md`/`AGENTS.md` and `docs/architecture/*.md` unchanged (no rule, command or top-level fact changed).
