# Lab wave 2: L11 net-issuance books, runner and scheduler entry (implementation plan)

Operator go-ahead 2026-12-21 (study file, dated note of that day): build L11's books as a new strategy. Backtest only: no
sleeve, no paper arm, no registry or scoreboard row. Spec: `docs/experiments/l11_net_issuance.md`; shared rules:
`docs/experiments/lab_README.md`. "Everything else" tier (validation books), so a branch and a draft PR. No real data is read here.

1. `validation/lab_issuance.py`: `L11Params` gains `enter_frac` 0.2 and `exit_frac` 0.4; `l11_schedules` (rank `ok` names by issuance inside each
   sector peer group, `lab_value.group_banded_selection`, equal weight, next-session fill, cash when nothing is ranked, a coverage-shaped log row
   per signal) for `low_issuance` and the exploratory mirror `high_issuance`; `comparison_starts` (primary = first invested fill of the first usable
   year, registered = first invested fill from 2010-01-01); `build_l11_books` (`simulate_book`, net of `TieredCostModel`).
2. `scripts/lab_backtest.py`: `run_l11` (primary d_t = low_issuance - equal_weight, raw; gate on both arms; exploratory: gross d_t, d_t from the
   registered start, high_issuance, random control, beta/alpha on equal weight); `--study l11` without `--coverage-only` now reads and can `--freeze`
   (refused on a partial EDGAR fetch, via `FETCHED_INPUTS`). The wave-2 guard block comes from PR #1715's `lab_guards`; the lottery guard reads
   unavailable because the 200-book runner does not exist yet.
3. `scripts/lab_scheduler.py`: `l11` in `GROUP_ORDER` (from2005 bars, `l11_facts` cache); the same wave-2 handling as L12's PR #1745 (no L9 window,
   L9's read does not wait for it, `guard_summary({})` says unavailable) so whichever lands first, the hunks are identical.
4. Docs: dated notes in `l11_net_issuance.md` (choices fixed before any read) and `lab_README.md`; `docs/architecture/validation-and-signals.md`
   and `testing.md`. Defaults changed: none (no setting, no paper behavior).
5. Tests: `tests/test_lab_l11_books.py` (new), `-k l11` runner tests in `tests/test_lab_backtest_coverage_studies.py` (the phase-1 "no return path"
   test is replaced), the pinned guard-log list in `tests/test_lab_scheduler.py`.

Open choice put to the operator: primary comparison start, first usable year (recommended, the default coded) or the literal registered 2010 rule.
