# L2 and L8 data fixes: implementation plan (2026-12-22)

Operator decisions of 2026-12-22: "Yes, fix both" and, for L2's start, "2017 if the fix clears 80%".
Method: the dated notes of 2026-12-22 in `docs/experiments/l8_value.md` and `l2_ml_ranker.md`.

## Code
1. `validation/lab_value.py`: average-share concepts in the trimmed facts; `share_count_check` (same-filing
   ratio plus the mis-scaled-average excuse); statuses `share_mismatch` / `no_share_check`; remove the FMP
   market-value screen; `share_check_by_year` and `pit_verdict` without check (A) or `abort`.
2. `validation/lab_ml_ranker.py`: equity concept order (item 1), the share check in `market_value_asof`,
   new statuses.
3. `scripts/lab_backtest.py`, `scripts/lab_sleeve_build.py`, `scripts/lab_scheduler.py`: drop the L8
   market-value fetch and cache; new facts cache names and kinds for L8 and L2; L2 sector supplement.
4. `forecasting/data/ticker_sectors_l2_supplement.csv` (generated on the Mac from FMP `/profile`).

## Verification
- Targeted tests: `tests/test_lab_value*.py`, `test_lab_ml_ranker.py`, `test_lab_backtest*.py`,
  `test_lab_sleeve_build*.py`, `test_lab_scheduler*.py`, including the lookahead perturbation tests and a
  mutation check; then the whole lab family and `python scripts/local_ci.py --profile quick`.
- Coverage-only passes for L2 and L8 on the Mac, from a scratch copy of the branch, isolated output folder,
  no returns. Show the operator the coverage and check counts before anything merges.

## Docs
`docs/experiments/{l8_value,l2_ml_ranker,lab_README}.md`, `docs/architecture/validation-and-signals.md`,
`docs/architecture/testing.md`, this plan, `.claude/lab_l2_l8_data_fix_{task,walkthrough}.md`.

## Deploy (after merge)
Pull on the Mac before the 02:30 ET pass of 31 December; `lab_scheduler.py --unhold l2`; remove
`lab_studies/.pit_abort_l8_value`.
