# Lab wave 2 registration: walkthrough (2026-12-08)

What changed: three pre-registered backtest-only study files (L11 net share issuance, L12 residual momentum,
L13 announcement-return drift), their index rows and a dated note in `docs/experiments/lab_README.md`, and three
backtest-only `LabStudy` entries in `execution/lab_registry.py`. No book, runner, scheduler entry, sleeve or
setting exists yet.

Why backtest only: the lab can detect only a Sharpe gain of about 0.8 in 12 months of paper trading, so the
backtest carries the evidence (lab_README.md). L10 set the precedent for registering without a paper arm.

How the choices were made: the groups came from a shortlist reviewed independently by Fable and Opus. L11 reuses
L8's EDGAR share-count method, L12 uses L1's raw rule as its control, and L13 reuses L7's event plumbing with its
own all-reporters control at D+2. Every file ends with a disclosure of what was public when it was written.

The dated note records the operator's decisions: wave 2 is its own Holm family of three (lab-wide bound about
43%), a risk-changing treatment is scored on alpha against its control, and the wave-2 lottery guard uses at
least 200 seeded random strategies and labels measured versus unavailable. The code for those guards is a later PR.

Verification: `tests/test_lab_registry.py`, `tests/test_pilots_experiments.py`, `tests/test_lab_l10_coverage.py` and
the whole `tests/test_lab_*.py` family (772 passed), plus the quick local-ci profile (see the PR).
