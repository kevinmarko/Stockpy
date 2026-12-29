# Walkthrough: stopped price series

`ET`'s bars stop at 2026-11-11. A run ending today waited for today's bar from every symbol, so it never finished
`ET` and failed all 37 strategies. The wait now applies only to a series missing 5 sessions or fewer. The stopped
series keeps its history and is named in a WARNING. Detail:
`docs/known_issues/eod_store_stopped_series_fails_todays_runs_2026_12.md`.

PR 1838 (the $1M floor) was merged before this was pushed, so this is its own PR.
