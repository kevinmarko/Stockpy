# Paper lab, live code: review fixes before the first fills (2026-11-30)

**Status: fixed in code (2026-11-30), PR "lab live review fixes"; merge after the 2026-12-01 pass.**
No frozen read was re-run or rewritten. Rule, date and interpretation changes are dated notes in
[`docs/experiments/lab_README.md`](../experiments/lab_README.md),
[`l1_momentum.md`](../experiments/l1_momentum.md) and [`l3_quality.md`](../experiments/l3_quality.md).

The paper lab (`execution/lab_*.py`, `scripts/lab_*.py`) starts filling on 2026-12-01: L1 and L6
monthly, the two shared controls monthly, L5 weekly (first fill 2026-12-07), L3 quarterly (first
fill 2027-01-04). An independent review of `origin/main` on 2026-11-30 listed findings against the
live code. Each was checked against the code before it was changed; none was refuted. One
interpretation (lr039) was settled without a behavior change, as asked.

## Operator decision: L3's reads count from its first fill

`execution/lab_registry.py` gave L3 the moved dates of the 2026-11-30 start note (fidelity
2027-02-26, edge 2027-11-30). L3 is quarterly, so from a 2026-12-01 start its first fill is
2027-01-04 and a three-month fidelity read would see one month of a quarterly book. The operator
decided its reads count from its first paper fill: fidelity 2027-04-01, edge 2028-01-03 (the
registered dates). L3 stays eligible from 2026-12-01. Consumers of the registry dates on main:
`pilots/experiments.py` (`_apply_lab_registry`, the Experiments screen's ETA) and the tests;
`lab_eligibility` does not read them; there is no `pilots/lab_scoreboard.py` on main, and the
webapp mock has no L3 row. Test: `tests/test_lab_registry.py::test_l3_reads_count_from_its_first_fill_per_the_2026_11_30_amendment`.

## Findings

| ID | Where | Finding (verified) | Fix |
|----|-------|--------------------|-----|
| lr018 | `scripts/lab_sleeve_build.py::write_marks` | `marks_allowed` only refuses after 09:30 ET of the next session, but `PaperCorporateActionsStep` applies splits and dividends to lab positions from 04:00 ET (and a manual cycle at any hour). A late pass valued post-split qty at the pre-split close (NAV inflated; marks are write-once, so the safety stops saw a false peak) and counted a dividend whose ex-date is after the close twice. | New `PaperAccountStore.corporate_action_effects_after(ids, after_ex_date)` (applied/accrued/paid effects with a later ex-date). A sleeve with one gets no mark for the session (`mark_gap`, a gap, never a guess); unreadable records = no marks that pass (fail closed). Chosen over a 04:00 ET cut-off because it is exact and cheap (one indexed query per pass). |
| lr019 | `scripts/lab_sleeve_build.py` (L1 managed) | The 02:30 ET pass reads VIX before FRED publishes the signal day's VIXCLS; `lab_books._asof` silently used the previous print (within its 5-session staleness). The backtest used same-day VIX. | Only when the crash filter can bind (SPY's as-traded close below its close 252 sessions earlier, `lab_books.spy_below_year_ago`, extracted from `managed_exposure` unchanged) the managed target needs a finite VIX print dated on the signal day; a NULL row (2026-11-27) counts as none. Otherwise it is held with an error and retried next pass (written late when the print arrives). Raw never waits; when SPY is above its year-ago level nothing waits. |
| lr020 | `SleeveBuilder.load_family` | Only SPY's last bar was checked before freezing targets. | Count the signal day's universe plus the names in each sleeve's latest target with no finite adjusted and as-traded close on the pinned session; above `STALE_LAST_BAR_MAX_FRAC` (2%, 10 of 500) hold the family's targets (error, retry). |
| lr020 (found while testing) | `SleeveBuilder.load_family` | The retry could never succeed: the bars cache, named for the end date, served the same incomplete bars back the next pass (also for a missing SPY bar when other names reached the day). | A held family drops its bars cache (a cache, never a record) so the retry refetches. |
| lr030 + #32 | `scripts/lab_sleeve_build.py --rehearse`, `scripts/lab_backtest.py::load_bars` | A rehearsal defaulted to the scheduler's cache dir and file names, so rehearsing today's date fed forming-bar data to the live targets (it happened on 2026-11-30; the files were quarantined by hand). `load_bars` cached bars under the requested end even when they stopped earlier. | Rehearsals default to `LOCAL_DATA_ROOT/lab_caches/rehearsal_cache` and refuse the scheduler's cache dir; a rehearsal and `load_family` refuse an end that is not a finished ET session (`lab_scheduler.pinned_end`). `load_bars` (explicit end) never writes a cache whose bars do not reach the last NYSE session on or before the end, and never serves such a cache. |
| lr031 | `scripts/lab_scheduler.py` | The `"<group> frozen"` guard-log line (the read date) was written in `finish_group` only after L9's window succeeded, so a failed window delayed it to a later night and could move a group's start by a month. | Same approach as held branch `lab-pr4-l7-l8-books` (#1567), identical hunks: `freeze_read` writes the line right after the frozen file appears; the later line is `"<group> lottery window"`. |
| lr021 | `lab_scheduler.draft_note` | The draft note was dated with the UTC date; `lab_eligibility.read_date` falls back to it. | ET date (`shared.market_hours.et_session_date`). |
| lr033 | `scripts/lab_backtest.py::freeze` | Exists-check, then `os.replace` from a fixed temp name: a run that raced could overwrite a frozen read. | `execution.lab_files.write_once` (unique temp, fsync, hard link that fails if the file exists). False = already frozen: `freeze` raises `FileExistsError`; `main` prints that another run froze it and discards its own result. |
| lr034 | `execution/paper_lab_ledger.py::lab_status` | `started` compared the UTC date with the ET start (said "started" from 19:00 ET the evening before). | `et_session_date`. |
| lr035 | tests | No test that L1's managed weights add up to the logged exposure, or of a forced crash month. | `tests/test_lab_books.py::test_l1_managed_weights_sum_to_the_logged_exposure` (with and without a forced crash), plus the live target's `invested == exposure_log.exposure` in the VIX test. |
| lr036 | tests | No test that a partly invested target keeps its cash. | `tests/test_lab_sleeves.py::test_plan_targets_keeps_a_partly_invested_targets_cash` and `..._end_to_end`. |
| lr037 | tests | No test of the worse-than-control stop for L1/L3, whose control is one of its own arms (the L5 tests use a shared control). | `tests/test_lab_safety_stops.py::test_the_treatment_is_stopped_against_its_own_control_arm[L1,L3]` and the exactly-15-points case. |
| lr038 | `scripts/lab_backtest.py::lab_gate_verdict` | Boundary tests were missing, and one exposed a real defect: exactly 15 points deeper than SPY failed for some values (`-0.18 - 0.15 == -0.32999999999999996`). | A 1e-12 rounding guard on the relative leg (as the safety stops have), so "no more than 15 points deeper" passes at exactly 15; 15.01 fails; DSR = 0.95, Sharpe = 0.5, max drawdown = 30% fail (strict). No frozen read is affected (they are never recomputed). |
| lr039 | `execution/lab_eligibility.py::group_start` | Settled by a dated note, no behavior change (as asked). "By then" means before the start date's first fill cycle; the code reads freeze dates as whole ET dates and applies a stricter form (any read frozen on the start date moves a month). | Note in lab_README (item 6), cited in `tests/test_lab_eligibility.py::test_group_start_dates_move_rule`. Only a read frozen between 00:00 ET and the first fill cycle of 2026-12-01 could differ; none can freeze then on main. |
| lr043 | `scripts/lab_sleeves.py --status` | Printed the worse-than-control value (treatment drawdown minus control drawdown) every night: a no-peek violation per lab_README "Before a read date". | Shown as measured / tripped only (value and reason hidden) unless the sleeve has a pause row; the stored evaluation row keeps the value. |
| lr044 | rule 5 | The random control is seeded by the signal day; rule 5 says "rebalance date". | Dated note: "rebalance date" is the signal day. Seed unchanged. |
| lr045 | `validation/lab_books.py::BookResult.summary` | L1's registered exploratory "worst month" was never computed. | Dated note: the frozen L1 read lacks it ("not computed"); the file is not rewritten. Arm summaries now carry `worst_month` and `worst_month_period` for future reads. |

## What did not change

Every registered rule, arm, gate threshold, metric, statistic, read date (other than L3's, by the
operator's decision) and decision rule; every frozen read, eligibility record and frozen target;
the random control's seed; `group_start`'s behavior. Defaults changed: none (no setting was added
or changed; `STALE_LAST_BAR_MAX_FRAC` is a module constant).

## Residual

- The per-sleeve drawdown lines of `--status` still show each sleeve's own drawdown from peak; a
  reader could subtract an arm's from its control's. lab_README's "Before a read date" lists what
  `lab_report.py` prints (no drawdown); the review asked only for the worse-than-control value, so
  the drawdown lines were left for the operator to decide.
- A held L1 managed target fills late (the step trades it at the next regular-hours cycle after it
  is written, with its lag recorded), as a late SPY bar already did.
