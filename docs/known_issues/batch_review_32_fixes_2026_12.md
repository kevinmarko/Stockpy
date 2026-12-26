# Batch review 32 fixes (2026-12-21)

A post-merge review of 13 PRs raised 32 findings (br001-br032). 1 is important, and it is fixed. 13 are fixed in all (br024 and br029 in a follow-up PR) and 19 need no change.

**The PRs:**
- #1737 (re-read: review 31's fix PR)
- the nightly CI: #1736 and #1738
- lab sleeves: #1739
- the bar window and alert digest: #1741 and #1743
- Robinhood logins: #1742
- lab wave 2: #1715 and #1749
- L12 and L11: #1745 and #1746
- L13 and the /grades check: #1748 and #1744

**How it ran.** In session (§2b): eight Sonnet reviewer subagents, one per group, each given the code only, with the two lenses (defects and speed). **$0 API spend.**
- Every finding was checked against current main before being classed.
- br001 was also checked against the live state file on the Mac.
- Every fix in the first PR has a regression test in `tests/test_batch_review_32_fixes.py`. Each fails on the pre-fix code; that was checked by running the file against unfixed main. The br024 and br029 follow-up's tests sit beside the code they cover (named in their rows).

**Not reviewed (test-only):** #1724 and #1740.

| Id | Where | What was wrong | Fix |
|----|-------|----------------|-----|
| br001 | `data/robinhood_portfolio.py::_auto_refresh_login_allowed` (#1742) | **Important.** Rule 3 (one unanswered unattended login per ET day) did not count the daemon's scheduled login. After an unanswered 08:40 prompt the 09:14 cycle sent a second prompt and blocked the cycle for 180 s. The live state file on 12-21 read `last_outcome: timeout` with no auto-refresh marker, so this would have happened on the next trading morning. | Fixed. The gate reads `robinhood_scheduled_login_state.json`: today's timeout, failed or cancelled scheduled login holds unattended logins for the rest of the day. Settings → Brokers → Refresh (forced) is unaffected. |
| br002 | same (#1742) | The time floor applies only while the scheduled login is on, so with it off a 04:14 prompt is still possible, and there is no evening cut-off. | No change needed. The live deployment runs with the scheduled login on, and a same-day evening prompt needs a snapshot older than 20 h after a morning success. |
| br003 | `data/robinhood_portfolio.py` held path (#1742) | When no login runs, a days-old cached snapshot was served with no age signal; the log line gave none. | Fixed. `_log_served_snapshot_age` logs the age: a WARNING past 24 h, INFO otherwise. |
| br004 | `fetch_account_snapshot` failure path (#1742) | Any exception counted as the day's unanswered attempt, including `RobinhoodLoginInProgress`, where no prompt of ours went out. | Fixed. A login already in progress (anywhere in the cause chain) is not recorded. |
| br005 | same (#1742) | A failure landing after a forced success re-arms the day's marker. | No change needed. The forced success leaves a fresh snapshot, which short-circuits before the gate for 20 h. |
| br006 | same (#1742) | The gated path re-reads the DB and state file each call. | No change needed: cheap reads, once per cycle. |
| br007 | `scripts/nightly_local_ci.sh` and `pilots/testing_health.py` (#1738) | An unfinished night (SIGKILL, crash, restart) got a push, but `last_status` kept the previous night's result, so the Testing health strip showed it green. | Fixed. The next run writes `<stamp> exit=unfinished log=<log>` for the dead run; the strip reads it as `bad`, result `failed`, with an "unfinished" reason. The new run's own result replaces it at its end. |
| br008 | `scripts/nightly_local_ci.sh` marker (#1738) | A concurrent live run's marker is overwritten by the second run. | No change needed. Concurrent nightlies are rare (daily timer, machine-wide suite lock), and the result is at worst a missed "unfinished" push. |
| br009 | `scripts/nightly_local_ci.sh` end of run (#1738) | A signal after `last_status` was written but before the trap was cleared rewrote a finished run as killed. | Fixed. Stop signals are ignored while the result is recorded and the marker removed, then the defaults come back. |
| br010 | `scripts/nightly_local_ci.sh::kill_tree` and `on_signal` (#1738) | Other small gaps: `kill_tree` does not wait for its children (a respawned worker could survive); a second signal during the killed push leaves the marker; a marker whose log is gone is removed with no push. | No change needed. launchd reaps the job's process group when the script exits, and the remaining cases are rare and leave at worst a duplicate or a missed push. |
| br011 | `forecasting/forecast_tracker.py::gate_side_by_side` (#1738) | A (symbol, day) with an earlier scorable row and a later unscorable one counts as scorable in `unscorable_days`. | No change needed: a negligible label edge. |
| br012 | `execution/lab_sleeves.py` planning quotes (#1739) | A memoised quote fetched before 09:30 ET could size a fill day's plan at the open. | No change needed. The first regular-hours cycle starts after the open (hourly at :14), so its own marks are regular-session; fills fetch their own fresh quote anyway. |
| br013 | `execution/fmp_paper_broker.py::get_planning_quote` (#1739) | One thread hop per name. | No change needed: no request, a small overhead. |
| br014 | `pipeline/advisory_inputs.py` advisory HMM SPY read (#1741) | A literal `lookback_days=504` matched the pipeline's SPY window only while `BARS_BACKFILL_DAYS` was 504. | Fixed: `serving_lookback_days()`. |
| br015 | `pipeline/production_steps.py::_warn_if_xsec_coverage_collapsed` (#1741) | It could warn every cycle if over half the universe has under 275 bars. | No change needed. That would be a real coverage gap worth the WARNING. |
| br016 | `scripts/scoring_parity_diff.py` (#1741) | It kept its own `max(450, BARS_BACKFILL_DAYS)` copy of the window rule. | Fixed: one `_served_window_days()` that calls the helper. |
| br017 | `watch_engine.digest_watch_alerts` (#1743) | Groups were ordered by size only, so a lone high-priority alert could sit last and be cut by the 3,000-character cap. | Fixed. Groups are ordered by their highest member priority, then size. |
| br018 | same (#1743) | Group counts used raw alerts, so a symbol firing through two rules was counted twice ("(12)" listing 11 names). | Fixed: counts are distinct symbols. |
| br019 | same (#1743) | The digest takes its members' highest priority. | No change needed: intended and documented. |
| br020 | `scripts/lab_backtest.py` wave-2 lottery block (#1715, #1749) | The 200 draws are measured on their own common days with the control inside the group's window. A draw still warming up starts later, and nothing recorded how many did. | Fixed (measurement only). The block records `draw_window`: the window's first day, the number of draws starting later and the latest start. The verdict is unchanged. Dated note in `docs/experiments/lab_README.md`. |
| br021 | `scripts/lab_backtest.py::wave2_lottery_block` (#1749) | With no comparison start (`t0` None) the L12/L13 lottery guard was measured over whole histories, not a window. | Fixed: unavailable, never a pass or a fail. Dated note in `lab_README.md`. |
| br022 | `scripts/lab_guards.py::guard_report` (#1715) | It cannot report a wave-2 family when `current` is None. | No change needed: a follow-up already listed in #1715, with no producer yet. |
| br023 | `scripts/lab_backtest.py` L13 events (#1748) | L13 never reads L7's dated `l7_events_<end>.pkl`, so the same `/earnings` rows can be pulled twice on one night. | No change needed. Deliberate: the 2026-12-21 L13 review note says L13 must never read L7's partial nightly pickle. It reads its own cache, then the reuse store, then one admitted job. |
| br024 | `scripts/lab_scheduler.py` (#1748, also L11 and L12) | `l13_events_<date>.pkl` and the other wave-2 dated caches are never pruned. Only L7's are. | **Fixed (follow-up).** The scheduler prunes wave 2's dated caches after each pass (`Scheduler.prune_wave2_caches`, L7's retention, one shared `execution/lab_files.py::prune_dated_caches`). The file named by the coverage `end`, which `--freeze` reads, is always kept. A coverage record file with no readable `end` (including `null`) deletes nothing, and a pass started with `--output-dir` and no `--cache-dir` skips the pruning. L12 has no dated cache. The growth was smaller than first written: a pending read reuses the coverage `end`, so new dated files come only from coverage runs (failed ones, and the successful one, whose file `--freeze` later reuses), not one a night while a read waits. Tests: `tests/test_lab_scheduler.py -k br024`. **Later (2026-12-22):** the two gaps this left open are closed. `Scheduler.prune_wave2_caches`, named above, has since been renamed `prune_group_caches`; it now also covers wave 1 (`l2_facts`, `l3_facts`, `l7_events`, `l8_facts`, `l8_mcaps`), and the sleeve builder's L7 pruning keeps the coverage record's `end` and is off with `--output-dir` and no `--cache-dir`. Because a checkout can override `OUTPUT_DIR` while sharing the cache folder, an empty `<stem>_<end>.pkl.keep` marker is written beside every cache a coverage record names, and no run deletes a marked date: by the coverage pass before it writes the record, at the start of every scheduler pass but a dry run, and before anything is pruned (the sleeve builder on its own marks L7 only, when it reaches L7's rows). Rollout order and limits: `docs/RUNBOOK.md` §3.25. Tests for the markers: `tests/test_lab_cache_keep_marks.py`. |
| br025 | `scripts/lab_backtest.py::run_l13` (#1748) | The comparison start floors at 2005-01-01 and ignores L13's own coverage window. | No change needed: the recorded coverage pass gives 2005-01-01. |
| br026 | `scripts/lab_backtest.py::run_l13` (#1748) | `l7_event_inputs` is built twice per run. | No change needed: once at freeze, seconds. |
| br027 | `scripts/lab_grades_coverage.py` (#1744) | The snapshot is dated by the machine's local date, and a merge rewrites `fetched_at`. | No change needed: a manual research script, and the date is a file label. |
| br028 | same (#1744) | Duplicate rows are counted in the back-fill shares. | No change needed: it does not change the zero-or-not conclusion. |
| br029 | `scripts/lab_backtest.py::run_l11` (#1746) | `window_matches_registered` compares the coverage start (2012-01-01) with `book_params.study_start` (2010-01-01 since the correction note), so it reads False on every real run and looks like an anomaly. | **Fixed (follow-up).** Replaced by `window_matches_coverage_pass`: the read's first usable year against the 2012 the coverage pass found. The L11 note calls only the 2010 floor "registered", and the primary window is a rule, not a date. A label: nothing acts on it. Dated note in `l11_net_issuance.md`. The draft note never printed the flag; only the frozen read carries it. Tests: `tests/test_lab_l11_books.py -k br029`. |
| br030 | `validation/lab_issuance.py` (#1746) | Coverage and schedules each parse every filing again. | No change needed: seconds to minutes at freeze. |
| br031 | `scripts/lab_backtest.py::run_l12` (#1745) | `l12_schedules` runs twice. | No change needed: already listed as a nit in #1745; seconds. |
| br032 | `scripts/lab_scheduler.py::freeze_coverage` for L11 (#1746) | A coverage-only pass on a failed EDGAR fetch writes a provisional coverage record. | No change needed. The read itself is refused until the fetch is clean, the same as L7 and L8. |

**#1737 (the re-read):** no findings. The reviewer traced the metrics `persist=False`, the Monte Carlo guard, the GDELT replay and deadline paths, the shadow admission test, the lookahead cap and the share-count pass-through.

**Defaults changed:** none.

**Behaviour changed:**
- br001 and br004: unattended Robinhood logins.
- br007 and br009: what the nightly records.
- br017 and br018: digest order and counts.
- br021: one lab guard can now be unavailable.
- br024: the lab scheduler now deletes old wave-2 dated caches.
- The rest are labels or measurement.

<!-- batch-review: raised=32 fixed=13 open=0 -->
