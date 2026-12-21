# L12 wave-2 lottery guard (walkthrough, 2026-12-21)

**What:** `scripts/lab_backtest.py::run_l12` now builds the 200 registered wave-2 draws with the shared
`wave2_lottery_books` (added with L11, #1746) and records `guard_inputs.wave2_lottery` through `wave2_lottery_block`:
the guard (status, p90, rank, counts) plus the table's provenance, alphas dropped.

**Which control:** equal weight, not `raw`. lab_README.md amendment (c) (2026-12-08) and the 2026-12-17 note item 3
define guard B as the group's alpha against the shared equal-weight book "whatever its primary control". The books run
on the equal-weight book's universe and bars (L12's own monthly universe); the window starts at L12's comparison start.

**Fail closed:** an exception in the 200-book build propagates; `main` returns 1 and nothing freezes (tested).

**Unchanged:** L12's primary metric (raw d_t), gate, decision rule, scheduler entry. Dated note appended to
`docs/experiments/l12_residual_momentum.md`. No L12 read existed when this was added.

**Tests:** `tests/test_lab_l12_residual_momentum.py` (an autouse fixture limits the draws to 3 for speed, so the
guard stays unavailable there; one test pins that the default path asks for the registered 200 on the read's universe
against the equal-weight book; one pins the crash behaviour).

**Defaults changed:** none.
