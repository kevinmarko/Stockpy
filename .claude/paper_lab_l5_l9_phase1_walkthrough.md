# Paper lab phase 1, studies L5 to L9: walkthrough

2026-11-26: plan only. No code, no data read, no backtest run. The plan
splits the work into four PRs so each is reviewable, and puts the L7/L8
coverage passes before any return book, as the study files require.
Checked on main before writing: no L5 to L9 code exists
(`scripts/lab_backtest.py` has `STUDIES = ("l1", "l3")`);
`extract_shares` returns 0.0 for missing shares, so the plan treats 0 as
missing.
