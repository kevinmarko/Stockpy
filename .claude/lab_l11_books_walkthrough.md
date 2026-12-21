# L11 books (walkthrough, 2026-12-21)

**What it does.** Each quarterly signal day (last session of March, June, September, December), every lab-universe name gets its net issuance from
two EDGAR cover-page share counts a year apart (the phase-1 reader). Inside each sector peer group, `low_issuance` buys the lowest-issuance 20% of
the names it could measure and keeps a name while it stays in the group's lowest 40%; equal weight, filled the next session. `high_issuance` is the
mirror, exploratory. A quarter where nothing can be ranked is cash, never a filler. The read compares `low_issuance` with the shared monthly
`equal_weight` book on net daily returns (raw d_t) and gates both.

**Why the window starts where it does.** 2010 and 2011 measure only 22% to 60% of the names, so the primary window starts at the first fill of the
first usable year (2012 on the real coverage); the literal registered start (first invested fill from 2010) is read beside it in the same frozen
read so neither can be picked afterwards.

**What is deliberately not here.** No sleeve or paper arm; no FMP market-value cross-check (operator, 2026-12-21); no 200-draw lottery books (the
guard reads unavailable, never fail); no real data was read.

**Checks.** `tests/test_lab_l11_books.py` (selection, band, exclusions, cash, lookahead mutation check, comparison start), the runner tests, the lab
test family and the quick local-ci tier (numbers in the PR).
