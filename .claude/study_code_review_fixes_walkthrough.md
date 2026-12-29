# Study-code review fixes: walkthrough

See `docs/known_issues/study_code_review_fixes_2026_12.md` for cause and fix.

Verification: the four new missing-macro and candidate tests failed before the source change
and pass after it. The risk gate, sleeve, lab, agent and macro-gate test files pass together
(3,245 tests). Quick local CI results are in the PR.

No setting default changes. Behaviour change on paper: with `MACRO_REGIME_GATE_ENABLED=false`,
a buy is now refused while macro data is unavailable; A1 candidates ignore the recession veto.
