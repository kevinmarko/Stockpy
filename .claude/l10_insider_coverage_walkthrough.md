# L10 insider coverage pass: walkthrough

What it is: `python3 scripts/lab_backtest.py --study l10 --coverage-only --insider-export CSV
--insider-export-sha256 HEX`. The hash is checked first (mismatch: exit 1, nothing read or fetched). The
lab universe (top 500 by 60-session dollar volume) is rebuilt on each rebalance date (first session on or
after calendar quarter end + 45 days). For each date the export is filtered (source, quarter, year, usable)
and read as symbol-by-quarter arrays; only quarters usable on that date are visible.

Readings that the registration left open are listed in the study file's 2026-12-01 dated note: what a
"real row" is, how the sparsity rule reaches the 8-quarter selling baseline (missing quarter = 0, NULL-count
row left out), what a "usable year" is, and that the sentinel rows are reported under rule 1 (they fail the
source rule before rule 4).

What it never does: compute a return, a momentum or a book; open `insider_stats` or any database for the
export; write a frozen read. The runner's only database access is the shared read-only candidate list.

Reading the output: by-year table, junk-filter drops by row year, fetch months, quarter omission, usable
years, medians of flagged names per quarter for each flag, flag rates against the exit flag's 1% to 25% kill
band, and the STOP line. STOP uses the net-buying median for the registered 25; the selling median is stated
and marked informational.

Tests: `tests/test_lab_l10_coverage.py`. Sector/size/momentum measures for the later backtest are fixed in the
study file's note (today's sector map, dollar-volume tercile because no market-cap history spans the window,
12-1 on adjusted closes), before any return was read.
