# Symbol rating unknown holding (B5): task tracker

- [x] Branch `symbol-rating-is-held-unknown` from origin/main
- [x] Operator design decision: additive `held_known` column
- [x] Store: column, migration, writer, auto-drop fail-open, get_recent
- [x] Pipeline: `_record_symbol_ratings`, `_apply_symbol_rating_columns`
- [x] Regression tests, run before (4 fail) and after (all pass)
- [x] Wider sweep: 930 passed
- [x] Docs: known issue + README row, HOW_TO_GUIDE, testing.md, findings, backlog
- [x] Quick gate (2nd run, clean tree at a4a46f3: all selected steps passed; 1st run red on an unrelated webapp test race, fixed in its own commit)
- [x] State-snapshot follow-up (operator asked mid-session)
- [ ] PR
