# Study automation D1, PR 2: the rule-study queue (walkthrough)

Plan: `.claude/study_automation_d1_implementation_plan.md` (APPROVED 2026-11-27, Part 2, with the
operator's answers). Branch `study-automation-d1-pr2`.

## What it does
- **The queue.** S4, S6 and S5 wait behind S2 and S3, in that order
  (`execution/rule_studies.py::STUDY_QUEUE`). `MAX_ACTIVE_STUDIES` stays 2.
- **A study holds a slot until its shadow read freezes.** It then settles:
  - its shadow ledger opens no new legs (open legs still exit);
  - an entry study's rule-arm paper sleeves open no new entries and only manage their open
    positions to exit (operator answer 4);
  - the slot frees.

  An unreadable, stale or pending frozen read never frees a slot.
- **`scripts/rule_study_queue.py`** runs on the 18:15 timer after the promotion. It activates in
  strict order. The head needs collection code, its `waits_for` studies settled (S5 waits for S2)
  and a free slot; otherwise nothing behind it moves, and the slot stays empty.
- **An activation** is a write-once record `OUTPUT_DIR/rule_studies/<study>_activation.json`, a
  push and a draft dated note. The study's start date, the next ET day, comes from the record.
- **Every runner sees an activated study** through `active_studies()`, `registered_studies()` and
  `get_study()` at call time: the shadow ledger, the universe, the report, the promotion, the
  cards and Experiments.
- **Unusable activation records.** A record that is unreadable, stale (the definition changed) or
  orphaned (no definition) collects nothing and still holds its slot.
- **`SUPPORTED_KINDS`.** The shadow runner, the report and the promotion skip a kind with no code.
- **Today nothing activates.** All three studies are `collection_not_built`; their collection code
  is D2.

## Files
| File | Change |
|---|---|
| `execution/rule_studies.py` | `STATUS_QUEUED`, `SUPPORTED_KINDS`, queue states; `QueuedStudy`, `STUDY_QUEUE`; `start_date` Optional (queued definitions only); validation split into `_validate_study` and `_validate_queue`; activation records (`activation_path`, `read_activation`, `definition_identity`, `resolve_queued`, `resolved_queue`, `activated_studies`); `active_studies` / `registered_studies` / `get_study` / `get_queued`; `is_supported_kind`, `collection_ready` |
| `execution/rule_study_queue.py` | New: `frozen_read`, `read_is_frozen`, `is_settled`, `slot_holders`, `plan`, `build_record`, `activate_due` |
| `scripts/rule_study_queue.py` | New CLI: `--status`, `--dry-run`, `--json` |
| `execution/rule_shadow.py` | Settling (no new legs for a frozen study) and the unsupported-kind skip |
| `execution/rule_arm_sleeves.py` | `ENTRY_READ_FROZEN`: no new entries after the shadow freeze, exits only. The check runs through `asyncio.to_thread` |
| `scripts/rule_study_report.py` | `--study` accepts queued ids and prints their state; unsupported kinds skipped |
| `execution/rule_study_promotion.py` | `run_all` skips unsupported kinds; `_combined_note` loops over `registered_studies()` |
| `pilots/rule_studies.py`, `pilots/experiments.py`, `pipeline/advisory_inputs.py` | `RULE_STUDIES` loops switched to `registered_studies()` |
| `settings.py`, `shared/env_io.py` | `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` (default True), in `ALLOWED_KEYS`, not dangerous |
| `scripts/com.investyo.daily-rule-evidence.plist` | Queue step between the promotion and M1 |
| Tests | New `tests/test_rule_study_queue.py`. Extended: `tests/test_rule_shadow.py`, `tests/test_rule_arm_sleeves.py`, `tests/test_rule_study_report.py`, `tests/test_rule_study_promotion.py`, `tests/test_pilots_rule_studies.py`, `tests/test_daily_rule_evidence_schedule.py` |
| Docs | Dated notes in S3 (answer 4), S4 and S6 (queue, answer 2), S5 (queue, waits for S2); the experiments README; RUNBOOK §3.27 (new) and §5.1; `docs/architecture/execution.md` and `testing.md` |

No change to `conftest.py`, `tests/_*.py`, dependencies, real-money or Robinhood paths, or
`CLAUDE.md`.

## Deviations from the plan
- **No helper move.** The plan moved `frozen_read_path`, `freeze_identity` and `_frozen_is_stale`
  to a new `execution/rule_study_files.py`. I kept them in `rule_study_read`, because tests
  monkeypatch them there. The queue imports them lazily. `rule_studies.py` stays stdlib + settings.
- **The doc hash is recorded but not checked.** `definition_identity` leaves out the doc file.
  Dated notes are appended to study files at any time, and checking the hash would make every
  activation stale.
- **Settled.** A study is settled when its read is frozen and its promotion is terminal (applied,
  rolled back or expired), or its read recommends nothing.
- **The queue payload for the screens** (`queue` and `slots` on `GET /strategy/rule-studies`) is
  PR 3.
- **Settings artifacts.** I did not regenerate the census and liveness files: repo policy is that
  PRs leave them alone and `scripts/regenerate_settings_artifacts.py` refreshes main nightly. The
  setting is not dangerous, so it needs no webapp mock entry; `MOCK_DANGEROUS_KEYS` lists only
  dangerous keys.

## Defaults and paper behavior that change
1. **A study whose shadow read is frozen opens no new shadow legs.** This applies to S2, S3 and
   every later study. Its open legs keep exiting. Before, it kept opening legs that no read used.
2. **S3's rule-arm paper sleeves open no new entries once S3's shadow read is frozen** (operator
   answer 4). They keep managing their open positions to exit. This changes paper trading, from S3's
   freeze on (its read point is about 60 observed sessions from 2026-11-25).
3. **New setting `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`, default true.** Today it activates
   nothing, because no queued study has collection code.
4. **The timer plist gains a step.** The installed copy has to be copied again and reloaded.

None of this touches real money, Robinhood, queue mode, credentials, main_pipeline orders, Kelly or
the track record.

## Verification (this session)
- **Targeted tests: 2094 passed, 3 skipped.** The run covered:
  - `test_rule_studies`, `test_rule_study_queue`;
  - `test_rule_shadow*`, `test_rule_arm_sleeves`, `test_entry_rule_arms`;
  - `test_rule_study_report`, `test_rule_study_promotion*`, `test_rule_study_read_module`,
    `test_rule_study_isolation_fixes`;
  - `test_pilots_experiments`, `test_pilots_rule_studies`, `test_pilots_rule_study_lab`,
    `test_pilots_strategy_matrix`, `test_pilots_api`;
  - the S3 suites, the schedule tests;
  - settings / env_io / census / liveness / keysets;
  - the cache, network, timeout, bootstrap, tensorflow-stub, monkeypatch and store-isolation guards;
  - the M1 tests.
- **Wider sweep: 3452 passed, 2 failed** (every test file importing a changed module). Both
  failures are on `origin/main` already, from `execution/lab_sleeves.py` (#1537), which this PR does
  not touch:
  - `test_risk_gate_missing_price_invariant::test_no_unreviewed_builder`;
  - `test_strategy_forward_test::test_only_forward_test_sleeves_pass_risk_skip`.
- `scripts/local_ci.py --profile quick`:
```
lint              PASS         0.3s
webapp-typecheck  PASS        17.9s
webapp-test       PASS       127.8s
webapp-build      PASS        20.0s
bandit            PASS        13.5s
ml-audit          SKIPPED      0.0s  no watched path changed vs origin/main
ml-lookahead      SKIPPED      0.0s  no watched path changed vs origin/main
== all selected steps passed
```

## Deferred
- **PR 3:**
  - the Rule Tests queue panel (`queue` and `slots` in the payload);
  - the Experiments M1 progress block;
  - hiding M1's sample server-side (operator answer 5).
- **D2:** S4, S6 and S5's collection code, their kinds in `SUPPORTED_KINDS`, their definitions,
  and the dated notes fixing answer 2 before activation.
