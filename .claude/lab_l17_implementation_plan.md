# Paper lab L17 (lower-turnover short-term reversal): implementation plan

Operator decision, 2026-12-23: "Build L17 as recommended". One $5,000 paper arm if both arms pass the gate; pass mark
p below 0.05 / 3. The rules are `docs/experiments/l17_low_turnover_reversal.md`, committed before any code. No
real L17 number is computed while building; tests are synthetic.

1. **Books** (`validation/lab_patient_reversal.py`): the sell rule only. Ranking, universe, timing, size and costs are
   L5's. `weekly_loser_ranks` is split out of `l5_schedules` so there is one ranking; L5's output must not change.
2. **Runner** (`scripts/lab_backtest.py::run_l17`): prices only, from 2005-01-01 on L5's bars, through `_wave3_read`.
3. **Guards** (`scripts/lab_guards.py`): family `wave4`, one member, its own alpha and bounds line. No other family changes.
4. **Scheduler**: last in the order, `from2005` bars.
5. **Eligibility** (`execution/lab_eligibility.py`): the primary control is another group's sleeve. The old branch
   assumed it was one of the group's own arms, which would have passed L17 without looking at L5.
6. **Sleeve**: in the `price` family, so the book is rebuilt from 2005 each night exactly as in the read.
7. **Surfaces and docs**: webapp mock row, study file, lab_README, architecture docs, testing index, RUNBOOK.
8. Two independent reviews, every finding fixed, lab tests, `local_ci.py --profile quick`.

Risk: the live book depends on 21 years of bars, so a vendor restatement or a changed candidate list can move it
between nights. Written targets are frozen, and the builder logs drift.
