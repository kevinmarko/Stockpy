# Study automation D1, PR 1: M1's automatic read (walkthrough)

Plan: `.claude/study_automation_d1_implementation_plan.md` (APPROVED 2026-11-27, Part 1). Study:
`docs/experiments/m1_module_sleeves.md`. Branch `study-automation-d1`.

## What it does
- `scripts/module_sleeve_read.py` runs as the last step of the weekday 18:15 ET timer
  `com.investyo.daily-rule-evidence`.
- **Before the read point** it prints counts and dates only. These are closed round trips per sleeve
  toward 120, the trips left out by reason, weeks elapsed and the control's projected read date.
- **The first run after the read day** freezes the read once, to `OUTPUT_DIR/module_sleeves/m1_read.json`.
  It sends one push and drafts `m1_note.md`. Later runs print the frozen file and do not read the database.
- **Report only.** It adopts nothing, writes no setting and places no order.

## Files
| File | Change |
|---|---|
| `execution/module_sleeve_study.py` | New. M1 constants, `study_trips`, `read_point`, `progress`, `cluster_bootstrap_p`, `build_read`, `frozen_identity_problem`, `load_rows` |
| `data/paper_account_store.py` | New read method `closed_trades_for_strategies` (strict, with the `partial_close` tag) |
| `scripts/module_sleeve_read.py` | New CLI: `run()` and `main()`, `--json`, `--dry-run`; exit 2 on unavailable data, an unreadable frozen file or a failed write |
| `scripts/com.investyo.daily-rule-evidence.plist` | Fourth step, after the promotion; header updated |
| `tests/test_module_sleeve_study.py`, `tests/test_module_sleeve_read.py` | New |
| `tests/test_paper_account_store.py`, `tests/test_daily_rule_evidence_schedule.py` | Extended |
| `docs/experiments/m1_module_sleeves.md` | Dated note: method details, the operator's answer 3, the disclosures, and the screens answer |
| `docs/experiments/README.md`, `docs/RUNBOOK.md` (§3.26 new, §5.1), `docs/architecture/execution.md`, `docs/architecture/testing.md` | Updated |

No change to `conftest.py`, `tests/_*.py`, dependencies or any real-money path.

## Method, as built (it matches the study file and the operator's answers)
- **Unit.** One closed round trip. Partial closes are merged with `model_trade_policy.merge_round_trips`.
- **Return.** `realized_pnl_pct`, which is net of both sides' costs over the entry notional, in percent points.
- **Which trips count.** Entry ET date after 2026-11-27.
- **Left out and counted by reason:**
  - still open (the last close row is a partial close);
  - no entry time;
  - a short;
  - no exit time;
  - a return that cannot be measured.
- **Read day.** R is the ET exit date of the control's 120th trip, or the hard stop 2027-11-26.
  The read freezes on the first run after R, over the trips exited on or before R.
- **Floors.** A module under 60 trips is UNDERPOWERED. A control under 60 makes every module UNDERPOWERED.
- **Bootstrap.** Week clusters, 10,000 draws, seeded with `[20261127, module index]`. A draw with an empty
  group is dropped and counted. A module with more than 1% of draws dropped is UNDERPOWERED; at exactly
  1% it is still measured. `p = share(D_b − D ≥ D)`.
- **Holm.** `rule_study_read.holm_adjust` over all 18; an UNDERPOWERED module enters at p = 1.
- **Verdict.** PASS needs a Holm-adjusted p strictly below 0.05 and D > 0. Anything else is NOT_DETECTED
  or UNDERPOWERED.
- **Exploratory, never part of a verdict.** Mean dollars per trip, Welch's one-sided p, the
  entry-session split.
- **Unavailable, said so.** Entries against plan, and the HMM regime share.

## Deviations from the plan
- **`not_registered`.** The plan said modules outside the 18 are listed. The loader queries only the
  19 study ids, so in production that count is always empty. `study_trips` still counts such rows when
  they are passed in. By construction a later module is outside the study.
- **A database that cannot be opened raises.** The plan said "a read-only store without the table
  returns []". An unopenable file now raises instead of returning []. Returning [] would read as zero
  trips, and at the hard stop that would freeze an all-UNDERPOWERED read. An existing file with no table
  still returns [].
- **Dry run.** At the read point `--dry-run` prints the read without freezing it. The read is
  deterministic, so the later freeze gives the same numbers.

## Verification (this session)
Targeted tests: 381 passed, 2 skipped, in 22.6 s. The run covered:
- `tests/test_module_sleeve_study.py`, `tests/test_module_sleeve_read.py`;
- `tests/test_paper_account_store.py`, `tests/test_daily_rule_evidence_schedule.py`;
- the guards: `tests/test_nightly_local_ci_schedule.py`, `tests/test_process_global_cache_isolation.py`,
  `tests/test_scripts_bootstrap.py`, `tests/test_round_trip_count_readers.py`,
  `tests/test_no_missing_call_timeouts.py`, `tests/test_measure_settings_census.py`,
  `tests/test_offline_network_guard_pinned.py`, `tests/test_tensorflow_stub_scoping.py`,
  `tests/test_monkeypatch_undo_guard.py`.

`scripts/local_ci.py --profile quick`:
```
lint              PASS         0.2s
webapp-typecheck  PASS        16.5s
webapp-test       PASS       129.8s
webapp-build      PASS        19.5s
bandit            PASS        13.1s
ml-audit          SKIPPED      0.0s  no watched path changed vs origin/main
ml-lookahead      SKIPPED      0.0s  no watched path changed vs origin/main
== all selected steps passed
```

## Defaults that changed
None. No new setting.
- The timer plist gains a fourth step. The installed copy in `~/Library/LaunchAgents` does not follow a
  `git pull`, so the operator copies the plist again and runs `launchctl unload` / `load`.
- Nothing trades differently.

## Deferred (later D1 PRs)
- **PR 2, the rule-study queue:**
  - the queue and activation;
  - the frozen-study rule: no new shadow legs once a study's read is frozen;
  - S3's rule-arm sleeves stop new entries after S3's shadow read freezes (operator answer 4);
  - the supported-kind check;
  - their docs and dated notes.
- **PR 3, the screens:**
  - Rule Tests queue panel;
  - Experiments M1 progress block;
  - **hiding M1's sample server-side** (operator answer 5). Until then, `GET /strategy/experiments`
    and the Paper Outcomes payload still serve module-vs-control excess over every trip, including
    trips entered after 2026-11-27.
