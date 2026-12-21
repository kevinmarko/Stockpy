# Batch review 31 minors (br004, br005, br008, br018): implementation plan

Operator request (2026-12-20): "fix the open review 31 minors br004 br005 br008 br018".
Source: `docs/known_issues/batch_review_31_fixes_2026_12.md`.

## br004: a nightly run that never finishes gets no push
- `scripts/nightly_local_ci.sh`: trap SIGTERM/SIGINT/SIGHUP. Run the regen step and `make local-ci`
  as background children the script `wait`s on, so a caught signal runs the trap at once. The trap
  SIGTERMs the whole child tree (`pgrep -P`, deepest first), writes the end line and
  `last_status` (`exit=128+signal`), and sends "killed".
- SIGKILL, a crash or a reboot: write `logs/nightly_ci/running` ("<stamp> pid=<pid> log=<path>") at the
  start and remove it at the end. The next run that finds it, with no live `nightly_local_ci.sh` at
  that pid, appends an `exit=unfinished` end line to the old log and sends "unfinished". No exit code
  is invented for `last_status`.
- `scripts/nightly_ci_notify.py`: new results `killed` and `unfinished` (high priority).
- `pilots/testing_health.py` needs no change. It parses any numeric exit (143 reads as failed), and the
  end line clears "in progress".

## br005: the red push's counts line
- Tie each pytest counts line to the local_ci step header (`== [i/n] <id>:`) it was printed under.
  On red, show only the lines of failing steps, labelled with the step. With no headers, show a line
  only if it itself reports failures or errors. Match `N errors in` summaries.
- Also read failed steps from each step's `-> FAIL|ERROR|TIMEOUT` line (present when the run is
  stopped before the summary block).

## br008: gate activity drops unscorable days
- `ForecastTracker.gate_side_by_side`: one query; the `scorable_rows_sql` predicate becomes a column
  (`(1 AND ...) AS scorable`). Activity is counted from every row; scoring uses only scorable rows
  (the exact former frame). New `activity["unscorable_days"]`.
- `scripts/forecast_skill_report.py`: the line reads "gate activity (every decided day): … (M matured,
  U unscorable)".

## br018: sector heat's GDELT calls have no deadline
- `GDELTVolumeSource.fetch_daily_counts(..., deadline=)` passes the deadline to `_gdelt_get`.
  `GDELTDeadlineReached` is logged at INFO.
- `compute_sector_heat_factors(..., deadline=)`: once the deadline has passed, no new call is made; the
  sectors it skips are absent (NaN) and named in one INFO line. Cache hits are still served.
- New setting `SECTOR_HEAT_MAX_SECONDS_PER_CYCLE` (default 120 s, 0 = none), registered in
  `shared/env_io.py` ALLOWED_KEYS and `pilots/settings_domains.py`. `_apply_sector_heat_factor`
  turns it into a deadline.
- `SECTOR_HEAT_ENABLED` is off by default and live, so this changes nothing live today.

## Tests
- `tests/test_nightly_ci_notify.py`: counts attribution, error-only summaries, killed and unfinished.
- `tests/test_nightly_local_ci_schedule.py`: a real SIGTERM (exit 143, the suite process is gone,
  killed push, marker removed), a stale marker (unfinished push), and a live concurrent run (no push).
- `tests/test_forecast_rebuild_f3.py`: unscorable days are counted in activity and not in scoring.
- `tests/test_sentiment_sources.py`, `tests/test_production_steps_sector_heat.py`: deadline paths.
- `tests/test_sector_heat_lookahead.py`: its fake fetch now accepts `deadline`.

## Docs
`docs/known_issues/batch_review_31_fixes_2026_12.md` (footer fixed=19 open=0) and its README row,
`docs/RUNBOOK.md` §5.1b (killed and unfinished pushes), `docs/signals/sector_heat_factor.md`
(settings table and failure mode), `docs/architecture/data-layer.md` (sector heat deadline).
No CLAUDE.md change.
