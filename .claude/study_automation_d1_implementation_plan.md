# Study automation D1: M1's automatic read and the rule-study queue

Status: **APPROVED** (2026-11-27; operator answers at the end). Parent plan: `.claude/study_automation_implementation_plan.md`
section D (approved 2026-11-27). "Everything else" tier: no production code until this is approved.

D1 has two pieces:

1. **M1's automatic read.** `scripts/module_sleeve_read.py` prints progress before the read point and
   freezes one read at it. Report-only.
2. **The rule-study queue.** A queued study (S4, then S6, then S5) becomes active by itself when an
   active study's read freezes. In D1 none of them can activate, because their collection code is D2.

Nothing in D1 adopts anything, changes a setting, places an order or touches real money.

## What exists today (verified in the code)

### M1's data
- Module sleeves trade as `strategy_id` `module/<name>`, with the control `module/control_random`
  (`execution/module_sleeve_ids.py`, `execution/module_sleeves.py` module docstring).
- Closed trades are rows of `paper_closed_trades` (`data/paper_account_store.py::PaperClosedTrade`).
  The fields M1 needs exist: `strategy_id`, `symbol`, `side`, `qty`, `entry_ts` (naive UTC, nullable),
  `entry_price`, `exit_ts`, `realized_pnl`, `realized_pnl_pct`, `partial_close`.
- `realized_pnl_pct` is a fraction, net of the exit commission and the prorated entry fees, over the
  closed qty's entry notional (`PaperAccountStore._record_closed_trade`). It is None when the entry price
  is degenerate. This is the study's primary metric, per trip.
- Partial closes: rows that share `(strategy_id, symbol, side, entry_ts)` are one position. When one of
  them is tagged `partial_close`, `execution/model_trade_policy.py::merge_round_trips` merges them into
  one trip: P&L summed, `realized_pnl_pct` = total P&L / total entry notional (`_merge_group`). Untagged
  rows written before 2026-11-26 are never merged (`is_partial_close`).
- `partial_close` is a deferred column. The only reader that fetches it is
  `PaperAccountStore._partial_close_flags` (used by `closed_round_trip_stats_by_strategy`).
  `execution/rule_study_read.py::_load_closed_trades` does not fetch it, so M1 cannot reuse that loader as is.
- The ET session of an instant is `shared/market_hours.py::et_session_date` (the America/New_York date).
- Holm: `execution/rule_study_read.py::holm_adjust` keeps every given arm in m. `validation/lab_stats.py::holm_step_down`
  does the same over a fixed family, unread = p 1.
- Progress ETA (counts and dates only, no outcome): `shared/study_sample_eta.py::project_eta`.
- Write-once publish by hard link: `execution/rule_study_read.py::_publish_once` (and the same pattern in
  `scripts/lab_scheduler.py::write_once`).
- Push: `alerting.notify(title, message, priority)`, never raises.
- `OUTPUT_DIR/module_sleeves/` already exists: it holds the sleeve step's latest targets file
  (`execution/module_sleeves.py::TARGETS_DIRNAME`, `targets_path`). That file is overwritten every
  session, so there is no history of each session's planned entries.

### The rule-study registry
- `execution/rule_studies.py::RULE_STUDIES` holds S2 and S3, both `status="active"`.
  `validate_registry` raises at import if more than `MAX_ACTIVE_STUDIES` (2) are active.
- `RuleStudy.start_date` is required. Every clock keys off it: legs before it are skipped
  (`execution/rule_shadow.py::plan_new_legs`, `before_study_start`), `weeks_elapsed` and the hard stop
  (`execution/rule_study_read.py::weeks_elapsed`, `build_report`), the start instant
  (`rule_studies.study_starts_at`), and the frozen read's identity (`rule_study_read._frozen_is_stale`
  compares `start_date`).
- `active_studies()` has many callers, each with its own meaning:
  - collection: `rule_shadow.run_rule_shadow` (exits evaluated only for the studies passed in; new legs);
  - the universe: `pipeline/advisory_inputs.py` (shadow-leg symbols);
  - the daily report: `scripts/rule_study_report.py::main`;
  - adoption: `execution/rule_study_promotion.py::run_all` and `_cross_study_block`;
  - the UI: `pilots/experiments.py::_load_rule_arm_registry`, and `pilots/rule_studies.py::_compute`
    iterates `RULE_STUDIES`;
  - `rule_studies.earnings_observation_days` (called from `main_orchestrator.py`).
- A read freezes write-once to `OUTPUT_DIR/rule_studies/<study>_read.json`
  (`rule_study_read.frozen_read_path`, `freeze_or_load_read`). A file whose registry identity changed is
  retired as `.stale-<stamp>` and rebuilt.
- A frozen study stays `active` today. It keeps opening new legs. The promotion still needs it in
  `active_studies()` to adopt it, and its adoption can wait for other studies
  (`_cross_study_block`: another active study that reads the key as a control and has not settled).
- **Unknown kinds are not safe today.** The code branches on `kind == KIND_ENTRY`, else exit
  (`rule_shadow._is_entry_study`, `rule_studies.pause_reason`, `rule_study_read.build_report`). A study of
  a new kind would silently run as an exit study, with its arms read as ATR multiples. So D1's rule
  "never activate a study whose collection code is not built" is load-bearing, and D1 also adds a
  fail-closed kind check (below).

### The timer
- `scripts/com.investyo.daily-rule-evidence.plist` runs, weekdays at 18:15 ET:
  `fill_entry_decision_outcomes.py --json`; `rule_study_report.py`; `rule_study_promotion.py --json`.
  The steps are joined by `;`, so one failing step does not stop the next.
  `tests/test_daily_rule_evidence_schedule.py` pins the order fill < report < promotion.

### The screens
- Rule Tests (`webapp/src/screens/RuleTests.tsx`) reads `GET /strategy/rule-studies`
  (`pilots/rule_studies.py::compute_rule_studies`): one card per `RULE_STUDIES` entry. There is no queue
  section. Queued studies are not shown anywhere except the docs.
- Experiments (`webapp/src/screens/Experiments.tsx`) reads `GET /strategy/experiments`
  (`pilots/experiments.py::compute_experiments`). Module rows (`_module_rows`) show rate metrics and
  `control.excess_pct`, the excess over `module/control_random`, computed by
  `pilots/paper_outcomes.py` over **all** closed trips, including trips entered after M1's registration.
  `PaperOutcomesPanel.tsx` and `SleeveDetailDrawer.tsx` show the same numbers.
- `signals/dynamic_weights.py` already feeds each sleeve's excess vs the control into the live signal
  weights (the paper factor, within 0.75 to 1.25). The sleeves pick names by raw module score
  (`execution/module_sleeves.py::select_top_k`), so this does not change M1's sample. It is a machine
  use of M1's data before the read, and it is disclosed in the M1 dated note (below).

## Part 1: M1's automatic read

### Files
- **New `execution/module_sleeve_study.py`** (the M1 library; numpy, no bootstrap, importable by the API).
  Pure functions plus one loader. Constants from the study file, each pinned by a test:
  - `M1_MODULES`: the 18 names, in the order the file lists them. `M1_M = 18`.
  - `CONTROL_ID = "module/control_random"`.
  - `REGISTERED_ON = date(2026, 11, 27)`. A trip counts when `et_session_date(entry_ts) > REGISTERED_ON`
    (the first such session is 2026-11-30, since 11-28 is a Saturday).
  - `PLANNED_N = 120`, `FLOOR_N = 60`, `HARD_STOP = REGISTERED_ON + 52 weeks = 2027-11-26`.
  - `DRAWS = 10_000`, `SEED = 20261127` (the file says "seeded"; the value is written in the frozen read).
  - `ALPHA = 0.05` (family-wise, one-sided).
- **New method `PaperAccountStore.closed_trades_for_strategies(strategy_ids)`** (read-only): one filtered
  query returning the fields above plus `partial_close` (via `_partial_close_flags`). It raises on a
  database error; a read-only store without the table returns []. `closed_round_trip_stats_by_strategy`
  is left as it is.
- **New `scripts/module_sleeve_read.py`** (CLI: `bootstrap()`, `main()`): progress or the frozen read,
  `--json`, `--dry-run` (computes, writes nothing, pushes nothing).

### Which trips count (`module_sleeve_study.study_trips`)
1. Load closed trades of the 18 `module/<name>` ids and the control, in one query.
2. Merge partial closes with `merge_round_trips` (strategy, symbol, side, entry_ts).
3. Drop, and count by reason:
   - `entry_ts_unknown`: no entry time (cannot be dated; never merged);
   - `before_registration`: ET entry date on or before 2026-11-27;
   - `still_open`: the trip's latest close row is tagged `partial_close` (part of the position is still
     open, so the round trip is not closed; the study reads closed trips only);
   - `not_long`: a short row (sleeves are long-only; never expected);
   - `return_unmeasured`: `realized_pnl_pct` None or not finite (never a 0).
4. A `module/<x>` id that is not one of the 18 is listed as `not_registered` and left out of m.

The n of a group is its count of measured trips. The read point uses the control's measured count.

### Read point and hard stop (`module_sleeve_study.read_day`)
- **D\*** = the ET exit date of the control's 120th measured trip, by exit time (ties by `trade_id`).
- **Read day R** = D\* when D\* is on or before the hard stop; else the hard stop (2027-11-26).
- **The read freezes on the first run whose ET date is after R.** It uses only trips whose ET exit date
  is on or before R. So the read does not depend on when the timer ran: a Mac asleep for a week freezes
  the same read. It also never misses a post-session close on day R (the 18:15 run on day R cannot see a
  close at 19:00; the next run can).
- Before that, the script prints progress only: measured trips per sleeve (module and control) toward
  120, the drop counts above, weeks since registration, weeks to the hard stop, and the control's
  projected read date (`project_eta` on the control's exit dates, with `hard_stop`). No mean, no
  difference, no p, no verdict. This is the rule in `docs/experiments/README.md` ("Report scripts show
  progress only").

### The read (`module_sleeve_study.build_read`, only at the read point)
For each of the 18 modules m, against the control, over the trips exited on or before R:
- `n_m`, `n_c`, `D = mean(r_m) − mean(r_c)` in percent points (r = `realized_pnl_pct` × 100).
- **UNDERPOWERED** when `n_m < 60` (p := 1). When `n_c < 60` (only possible at the hard stop), every
  module is UNDERPOWERED (p := 1): there is no measured control to compare with.
- **Week-clustered bootstrap**, as the study file states:
  - clusters = ISO weeks of the ET entry date;
  - the cluster set is every week in which module m or the control has a trip;
  - each draw takes that many weeks with replacement (`np.random.default_rng([SEED, index of m])`),
    and takes both groups' trips from the drawn weeks;
  - `D_b = mean(module trips drawn) − mean(control trips drawn)`;
  - a draw where either group has no trip is undefined: it is dropped and counted (`undefined_draws`);
  - `p = share of defined draws with (D_b − D) ≥ D`.
  - If more than 1% of draws are undefined, module m is UNDERPOWERED (see open question 3).
- **Holm** across all 18 with `holm_adjust` (m = 18 always; an UNDERPOWERED module enters with p = 1).
- **Verdict**: `PASS` when Holm-adjusted p < 0.05 and D > 0. Else `NOT_DETECTED`, or `UNDERPOWERED`.
  The text says "not detected at about 3.7 points", never "does not work".
- **Exploratory, never part of the verdict** (labelled so in the file and the text):
  - mean dollars per trip, each group (the operator's literal "profit per trade");
  - Welch's t one-sided p (`scipy.stats.ttest_ind(equal_var=False)`), as the file asks;
  - each sleeve's trips by entry session, regular vs pre/post (the sleeves trade the extended sessions
    since 2026-11-25, per `execution/module_sleeves.py::run_module_sleeves`; the study file says
    regular hours only, so this is disclosed);
  - "entries against plan": **unavailable**, because the targets file keeps only the latest session;
  - each group's HMM regime share: **unavailable**, because no dated regime series is stored (none was
    found in this survey; the build re-checks `regime/` and says unavailable if there is still none).
- The read file also stores: the 18 names, m, seed, draws, R, D\* (or null) and why R was chosen, every
  drop count, the git commit of the code (`git rev-parse HEAD`, with a timeout; null if unavailable),
  and `report_only: true`.

### Freeze, push, note (`scripts/module_sleeve_read.py`)
- **Frozen file**: `OUTPUT_DIR/module_sleeves/m1_read.json`, the path the study file registers.
  Write-once by hard link (`rule_study_read._publish_once`). A run that loses a race loads the winner.
- **Later runs print the frozen file.** They never recompute. A file that cannot be parsed is reported
  (exit 2), never overwritten and never re-frozen.
- **Never frozen on missing data.** A database error, or an unreadable `partial_close` column, means
  "data unavailable" (exit 2). The read waits for the next run. An empty table is a real zero
  (progress shows 0 trips), not an error.
- **Push** (`alerting.notify`, priority "default"), only by the run that published the file:
  "M1 read frozen: k of 18 modules PASS (Holm); report only, nothing changed", with the path.
- **Draft dated note**: `OUTPUT_DIR/module_sleeves/m1_note.md`, write-once, for an agent to append to
  `docs/experiments/m1_module_sleeves.md` in a docs PR. The study file stays append-only.
- **Report only.** The script imports nothing that writes settings: no `runtime_flags_writer`, no
  `shared.env_io`, no `execution.rule_study_promotion`, no order or broker module. It writes only the two
  files above. `SIGNAL_WEIGHTS` and every other setting are untouched.

### The timer
Add `scripts/module_sleeve_read.py` to `com.investyo.daily-rule-evidence.plist`, as the last step
(after the queue step of Part 2), with its own `echo "== ... m1"` line. It runs daily at 18:15 ET,
which keeps the freeze within one weekday of the read day. No new plist.

## Part 2: the rule-study queue

### Where the queue lives (`execution/rule_studies.py`, stdlib + settings only)
- New dataclass `QueuedStudy(study_id, title, doc_path, position, registered_on, waits_for=(),
  definition=None)`.
  - `definition` is the study's `RuleStudy`, built by D2. In D1 it is **None for all three**.
  - `waits_for`: study ids that must be **settled** first (read frozen, and promotion terminal or nothing
    to adopt). S5 waits for `s2_atr_stop`, because S5's file says its control, the 2.5× ATR stop, is what
    S2 may change. S4 and S6: see open question 2.
- New tuple `STUDY_QUEUE`, in registration order:
  1. `s4_extended_hours_entries` (file `docs/experiments/s4_extended_hours_entries.md`);
  2. `s6_sizing`;
  3. `s5_exit_rules`.
  The ids are the stems of the frozen read paths each file registers
  (`OUTPUT_DIR/rule_studies/<id>_read.json`).
- `RULE_STUDIES` is unchanged: S2 and S3 stay as they are, so every test that patches it keeps working.
- New status `STATUS_QUEUED = "queued"`. A D2 definition must carry it. `RuleStudy.start_date` becomes
  `Optional[date]`: None is allowed only with `status="queued"`; validation rejects every other mix.
  Callers never see a None start date, because only resolved studies (below) leave the module.
- `validate_registry` (still run at import) adds:
  - ids unique across `RULE_STUDIES` and `STUDY_QUEUE`;
  - positions 1..n, unique;
  - `waits_for` names known ids;
  - each non-None definition passes the existing per-study checks, with `status="queued"`,
    `start_date=None`, `kind` in `SUPPORTED_KINDS`.
  - The count of `status="active"` in `RULE_STUDIES` must still be ≤ `MAX_ACTIVE_STUDIES`. Queued entries
    never count. **The import-time check holds unchanged.**
- New `SUPPORTED_KINDS = frozenset({KIND_EXIT, KIND_ENTRY})`: the kinds whose collection, report and
  promotion code exist. D2 adds a kind here in the same PR as that code.

### How activation is recorded
- One write-once file per activated study: `OUTPUT_DIR/rule_studies/<study>_activation.json`, next to
  its future read. Written by hard link (`_publish_once`), so it can never be overwritten.
- It holds:
  - `study_id`, `position`, `activated_at` (UTC ISO), `activated_by` (`scripts/rule_study_queue.py`);
  - `start_date`: the ET calendar day **after** the activation's ET date. Activation runs at 18:15 ET,
    inside the post session; starting the next day means no partial session, and S4's after-hours
    entries of that evening are not in its cohort. A weekend or holiday start is harmless: no entries
    exist that day.
  - `freed_by`: the study whose freeze freed the slot, its read path, the SHA-256 of that file, and
    its `today_et`;
  - `slots`: the holders before and after;
  - `definition_identity`: the registered facts the activation is valid for (kind, arms, control
    arm, control setting, planned n, hard stop weeks, doc path, and the doc file's SHA-256);
  - `controls_in_force`: the live value of every control setting the study reads at that moment (S6's
    file asks for the probe weight in force at activation to be recorded);
  - the git commit (bounded `git rev-parse HEAD`, null if unavailable).
- The start date, the cohort, the planned n, the hard stop, `weeks_elapsed` and the sample ETA all key
  off `start_date` from this file. The power math in S4, S5 and S6 assumes exactly this ("collection
  starts when the study becomes active").

### How the rest of the code sees an activated study (`execution/rule_studies.py`)
- New `resolved_queue()` reads the activation files (stdlib JSON) and returns, per queued study, its
  state and, when activated, `dataclasses.replace(definition, status="active", start_date=<file's>)`.
  The read is done at call time, so the daemon picks an activation up on its next cycle without a restart.
  No module-level cache (so nothing to add to `tests/_process_global_caches.py`).
- `active_studies()` = the active `RULE_STUDIES` plus the resolved activated studies. Every existing
  caller (collection, universe, report, promotion, Experiments) then handles an activated study with no
  change of its own.
- New `registered_studies()` = `RULE_STUDIES` plus resolved activated studies. It replaces the bare
  `RULE_STUDIES` loops that need start dates: `pilots/rule_studies.py::_compute` and `read_study_legs`,
  `scripts/rule_study_report.py::main` (`--study` choices), `rule_study_promotion._combined_note`.
  `get_study(id)` returns the resolved study, or None for a queued study that is not activated.
- An activation file that cannot be read or parsed, or whose `definition_identity` no longer matches the
  registry: the study is **not active** (collects nothing), the reason is shown, and **it still holds
  its slot** (fail closed: the cap can never be exceeded because a file was unreadable). The queue never
  writes over it; the operator decides (RUNBOOK).

### When a slot frees, and who holds one (`execution/rule_study_queue.py`, new)
- A study **holds a slot** while it is active and its shadow read is not frozen. It **settles** once
  `<study>_read.json` exists, parses and is not stale (the same identity check as
  `rule_study_read._frozen_is_stale`). An unreadable or stale frozen file does **not** free the slot.
- `slot_holders()` = active studies (static and activated) whose read is not frozen, plus activations
  that are unreadable. It must stay ≤ `MAX_ACTIVE_STUDIES`.
- **For S3**, the slot frees when its shadow read (`s3_entry_rules_read.json`) freezes, as the S4 file
  says ("when an active study's read freezes"). Its sleeve read and promotion still finish afterwards.
- **Settling studies open no new shadow legs** (new in D1). `rule_shadow.run_rule_shadow` skips phase 2
  for a study whose read is frozen (summary `settling: read_frozen`). Its open legs keep exiting, as for a
  paused study. Today a frozen study keeps opening legs that no read uses. Without this, "a slot frees"
  would not mean collection stopped, and three studies would collect at once. Rule-arm paper sleeves are
  not changed in D1 (open question 4).
- To keep the shared stale check light, `frozen_read_path`, `freeze_identity` and `_frozen_is_stale` move
  to a new stdlib-only `execution/rule_study_files.py`. `rule_study_read` re-exports them under the same
  names, so nothing else changes.

### The activation step (`execution/rule_study_queue.py::activate_due`, CLI `scripts/rule_study_queue.py`)
Run once per pass, under a file lock (`fcntl`, as `scripts/lab_scheduler.py` does). Steps:
1. Compute `slot_holders()`. If it is already above `MAX_ACTIVE_STUDIES` (only possible if a code change
   re-based a frozen study): activate nothing, push a high-priority alert, exit 2.
2. Walk the queue **in position order**. For the first not-activated entry:
   - `collection_not_built`: `definition` is None, or its kind is not in `SUPPORTED_KINDS`.
   - `waiting_for:<id>`: a `waits_for` study has not settled.
   - `waiting_for_slot`: no free slot.
   - otherwise it is due: write its activation file, push, draft its dated note, recount, repeat.
   - **Strict order**: when the head cannot activate, nothing behind it activates in that pass (open
     question 1). Entries behind it show `queued_behind:<head id>` plus their own readiness.
3. `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` (new setting, default **true**, per the default-value
   policy; paper-only, virtual legs, no capital) off: the step reports what it would activate and
   writes nothing. It never deactivates a study already active.
4. A race between two runs: both target the same head; the hard link lets one win; the loser reloads
   and recounts. The lock makes this rare.
- **Push** on each activation ("Rule study S4 activated: collection starts <date>; slot freed by S3's
  frozen read"). **No push** while a study only waits; the reason is in the CLI and the UI.
- **Draft dated note**: `OUTPUT_DIR/rule_studies/<study>_activation_note.md`, write-once, with the
  activation time, the start date and the controls in force, for an agent to append to the study file.
- `--status` prints the queue and the slots; `--json`; `--dry-run`.
- Timer: `scripts/rule_study_queue.py --json` runs **after** `rule_study_promotion.py` (an adoption that
  changes a control is in force before `controls_in_force` is recorded) and before the M1 read.

### In D1, what actually happens
S2 and S3 both hold slots (neither read is frozen). All three definitions are None. So the queue shows
S4 `collection_not_built` (and `waiting_for_slot`), S6 and S5 `queued_behind:s4_extended_hours_entries`.
Nothing activates. Even after S3 freezes, S4 stays queued, its slot stays free, and nothing collects in it.

### How D2 plugs in
For each study, in queue order, one D2 PR:
1. Build its collection (new shadow-arm kind and leg state in `execution/rule_shadow.py` / `data/rule_shadow_store.py`),
   its report and read point (`execution/rule_study_read.py`), its promotion behavior (an allowlisted
   paper key, or report-only as S4's and S5's files say), and its Rule Tests card.
2. Add its kind to `SUPPORTED_KINDS`, and set `definition` on its `STUDY_QUEUE` entry (`status="queued"`,
   `start_date=None`).
3. Its tests include one that resolves an activation file for it and runs one shadow cycle.
From then on the queue activates it when its turn and a slot come. D2 adds no activation code.

### Fail-closed kind check (new in D1)
`rule_shadow.run_rule_shadow`, `scripts/rule_study_report.py::main` and `rule_study_promotion.run_all`
skip, with a logged reason, any study whose kind is not in `SUPPORTED_KINDS`. Today every study passes
it. It stops a half-built kind from ever running as an exit study.

## Part 3: the screens

- **Rule Tests, the queue.** `GET /strategy/rule-studies` gains `queue` (each entry: `study_id`, `title`,
  `doc_path`, `position`, `state`, `reason`, `activated_at`, `start_date`, `controls_in_force`) and
  `slots` (`max`, `held`, `holders`). Activated studies also get their normal card. `RuleTests.tsx` adds a
  "Queue" section under the cards. Changes: `webapp/src/api/types.ts`, `client.ts` (same endpoint), and
  `mock.ts` with honest fixtures: `collection_not_built`, `queued_behind`, `waiting_for:s2_atr_stop`, one
  activated study, and one `activation_unreadable`.
- **Experiments, M1 progress.** `GET /strategy/experiments` gains an `m1` block: `read_state`
  (`collecting` | `frozen` | `frozen_unreadable` | `data_unavailable`), trips per sleeve toward 120, the
  control's projected read date, weeks to the hard stop; and, once frozen, each module's verdict from
  the frozen file only. A GET never computes a difference or a p (it calls the progress function only,
  like `pilots/rule_studies.py` with `compute_results=False`). Module rows get `m1_trips` and `m1_verdict`.
  The import stays lazy (the `tests/test_pilots_strategy_matrix.py` allowlist gets
  `execution.module_sleeve_study`).
- **No peeking on module rows: open question 5.** The rows and `PaperOutcomesPanel` show excess vs the
  control over all trips, M1's sample included. Recommended: until M1 is frozen, compute those shown
  numbers over trips entered on or before 2026-11-27 only, labelled "before M1 (seen data)", as rule-arm
  rows already withhold theirs. `signals/dynamic_weights.py`'s machine input is not changed.
- Mock and live parity: `npm run --prefix webapp typecheck` and a live backend check, per CLAUDE.md.

## Tests

### Part 1
- **`tests/test_module_sleeve_study.py`** (new):
  - the constants: the 18 names equal the study file's list (parsed from the doc), m 18, 120, 60, the
    hard stop 2027-11-26, the registration day; every name is registered in `signals.registry.global_registry`;
  - trip filter boundaries: entered 2026-11-27 23:59 ET out; 2026-11-28 00:00 ET in; a UTC instant on
    11-28 that is 11-27 ET out; no `entry_ts` counted as `entry_ts_unknown`;
  - partial closes: two tagged rows merge to one trip with P&L over total notional; a trip whose latest
    row is tagged partial is `still_open`; untagged pre-2026-11-26 rows are not merged;
  - `realized_pnl_pct` None or NaN is `return_unmeasured`, never 0;
  - read day: the control's 119th trip, not yet; the 120th on day D, R = D; a run on D itself does not
    freeze; a run on D+1 or D+5 freezes the same read, with closes after D left out; ties at the 120th by
    `trade_id`; no D\* by the hard stop, R = 2027-11-26; D\* after the hard stop, R = the hard stop;
  - progress output has no mean, difference, p or verdict key (asserted on the dict and the text);
  - bootstrap: seeded and repeatable; a known shift gives p near 0; no shift gives p near 0.5; weeks
    keep both groups' trips together; undefined draws counted; above 1%, UNDERPOWERED;
  - floors: module 59 UNDERPOWERED and p 1; 60 gets a verdict; control under 60 at the hard stop makes
    all 18 UNDERPOWERED; a module with no trips stays in m with p 1;
  - Holm: m is 18 whatever is read; PASS needs adjusted p < 0.05 and D > 0 (an adjusted p of exactly
    0.05 is not a pass; D ≤ 0 with a small p is not a pass);
  - a `module/<x>` not in the 18 is `not_registered` and not in m;
  - exploratory fields are present and labelled, and none enters the verdict (changing them does not change it).
- **`tests/test_module_sleeve_read.py`** (new, the CLI):
  - freezes once under a tmp `OUTPUT_DIR`; a second run prints the same file and does not push again;
  - a race (two publishes) leaves one file; the loser loads it;
  - an unparseable frozen file: exit 2, the file byte-identical, no re-freeze;
  - a database error: exit 2, nothing written, no push;
  - `--dry-run` writes and pushes nothing;
  - **no adoption, no settings write**: with `runtime_flags_writer.write_override`,
    `shared.env_io.write_setting` / `write_many` / `write_many_atomic` patched to raise, a full freeze
    succeeds and none was called; every `settings` field is equal before and after; the only new files
    are `module_sleeves/m1_read.json` and `module_sleeves/m1_note.md`; an AST check that
    `execution/module_sleeve_study.py` and `scripts/module_sleeve_read.py` import none of
    `runtime_flags_writer`, `shared.env_io`, `execution.rule_study_promotion`, `execution.order_manager`,
    `execution.broker_selection`.
- **`tests/test_paper_account_store.py`** (extend; or the store's existing test file): the new read
  method, with and without the `partial_close` column, filtered by id, raises on a database error.
- **`tests/test_daily_rule_evidence_schedule.py`** (extend): order fill < report < promotion < queue < m1;
  both new scripts exist; no `--dry-run`.

### Part 2
- **`tests/test_rule_studies.py`** (extend):
  - `STUDY_QUEUE` is S4, S6, S5 at positions 1, 2, 3; ids match the read paths in each file; each doc
    exists and says QUEUED; S5 `waits_for` includes `s2_atr_stop`;
  - in D1 every definition is None;
  - `validate_registry` rejects: a duplicate id across the two tuples, a repeated or missing position,
    an unknown `waits_for`, a definition with `status="active"`, a queued definition with a start date,
    an active study with `start_date=None`, a definition with a kind not in `SUPPORTED_KINDS`;
  - the import-time cap still counts only `RULE_STUDIES` actives;
  - `test_active_studies_within_cap` is replaced by "slot holders ≤ MAX" (it stays true with no
    activation files);
  - resolution: no file, not active; a valid file, active with the file's start date and the
    definition's arms; an unparseable file, not active and holding a slot; an identity mismatch, not
    active and holding a slot; `get_study` on a not-activated queued id returns None.
- **`tests/test_rule_study_queue.py`** (new):
  - two holders, nothing activates (`waiting_for_slot`);
  - one frozen read and a definition None: nothing activates, `collection_not_built`, slot free;
  - strict order: head not built, a later built study still does not activate;
  - a ready head with a free slot activates once: file fields, start date = next ET day (18:15 ET on a
    Friday gives Saturday), `freed_by` with the frozen file's hash, `controls_in_force`, one push, one note;
  - two slots free at once activate two, in order;
  - `waits_for` not settled holds the study, even with a free slot;
  - an unreadable or stale frozen read does not free a slot;
  - holders above MAX: activates nothing, alerts, exit 2;
  - the setting off: reports, writes nothing, deactivates nothing;
  - a concurrent second run never writes a second activation;
  - the activation step never writes a setting (same patched-writer guard as M1).
- **`tests/test_rule_shadow.py`** (extend): a study with a frozen read opens no new legs and still closes
  its open legs; an activated queued study (fixture definition of kind exit) opens legs only for entries
  on or after its activation start date; a study of an unsupported kind is skipped with a reason.
- **`tests/test_rule_study_report.py`** and **`tests/test_rule_study_promotion.py`** (extend): an
  activated study is reported and considered for promotion through `active_studies()`; an unsupported
  kind is skipped; `--study` accepts an activated id and prints "queued: <reason>" for one that is not.
- **`tests/test_rule_study_read_module.py`** (extend): the moved names re-export unchanged.
- **`tests/test_measure_settings_census.py`** / settings classification tests: the new setting is
  classified (`settings_keysets.py`) and ships true.

### Part 3
- **`tests/test_pilots_rule_studies.py`** (extend): `queue` and `slots` for each state, including
  `activation_unreadable`; an activated study gets a card with its activation start date; the GET never
  writes an activation or a read file.
- **`tests/test_pilots_experiments.py`** (extend): the `m1` block for each `read_state`; no difference or
  p before the freeze; the verdicts come from the frozen file only; one broken source never blanks the rest.
- **`webapp/src/screens/RuleTests.test.tsx`** and **`Experiments.test.tsx`** (extend): the queue section
  and the M1 progress render, including the degraded fixtures.

## Documentation
- `docs/experiments/m1_module_sleeves.md`: a dated note, added before the read (no outcome read): the
  method details the file leaves to the code (the read-day cut, the seed, undefined draws, a control
  under 60, `still_open`), the extended-session disclosure, and the dynamic-weights disclosure.
- `docs/experiments/s4_*.md`, `s5_*.md`, `s6_*.md`: a dated note each: the activation code exists, where
  the activation record goes, and that the study stays queued until its collection code is built.
- `docs/experiments/README.md`: the queue rule gets its mechanism and file paths; the index notes
  "queued (collection code not built)".
- `docs/RUNBOOK.md`: §3.21 (the queue step and the settling rule), §5.1 (the timer's two new steps),
  and a new subsection: see the queue (`python scripts/rule_study_queue.py --status`), turn auto-activation
  off, and what to do with an unreadable or stale activation file.
- `docs/architecture/validation-and-signals.md` and `docs/architecture/execution.md`: the queue, slot
  holders, settling, `rule_study_files.py`, `module_sleeve_study.py`.
- `docs/architecture/testing.md`: the new and extended test files.
- `docs/architecture/webapp-and-gui.md`: the Rule Tests queue section and the Experiments M1 block.
- `CLAUDE.md` / `AGENTS.md`: no change expected (no rule or command changes). If the reviewer wants the
  queue named in the daemon step list's `RuleShadowStep` sentence, it is one clause, mirrored.

## PR split (each with its targeted tests and `make local-ci ARGS="--profile quick"`; results in the PR)
1. **PR 1, M1 read (backend).** `execution/module_sleeve_study.py`, the store read method,
   `scripts/module_sleeve_read.py`, the plist line, Part 1 tests, the M1 dated note, RUNBOOK §5.1,
   testing.md. The plist test then pins fill < report < promotion < m1 (PR 2 inserts the queue).
2. **PR 2, the queue.** `rule_studies.py` (queue, resolution, `SUPPORTED_KINDS`), `rule_study_files.py`,
   `rule_study_queue.py` and its CLI, the settling rule and kind check in `rule_shadow.py`, the report,
   promotion and `pilots/rule_studies.py` registry switches, the setting, the plist line, Part 2 tests,
   the S4/S5/S6 and README notes, RUNBOOK, architecture docs.
3. **PR 3, the screens.** `pilots/rule_studies.py` `queue`/`slots`, `pilots/experiments.py` `m1`,
   types/client/mock, `RuleTests.tsx`, `Experiments.tsx`, their tests, a `npm run dev` browser check
   (console and visual), webapp-and-gui.md. Open question 5's answer lands here.

**Defaults that change (said in each PR):** a frozen study stops opening new shadow legs (PR 2). New
setting `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` ships **true** (PR 2). Nothing else; no real-money,
Robinhood, queue-mode or credential key is touched. The timer plist changes, and the operator reloads it
(`launchctl unload` / `load`), as for every timer.

## Open questions for the operator
1. **Strict queue order?** The files fix S4, then S6, then S5. If D2 finished S6 before S4, should S6
   take a free slot ahead of S4? **Recommended: no, strict order.** The files register the order, and S6's
   power math assumes its start after S4's. D2 should build in queue order, so this should not bite.
2. **S2's adoption while S4 or S6 runs.** S4 and S6 use the live ATR stop on both arms. If either counts
   `PAPER_PIPELINE_ATR_STOP_MULTIPLE` as a control key, a later S2 ADOPT is held by the promotion's
   cross-study rule (`rule_study_promotion._cross_study_block`) until that study settles, and S2's read
   would expire after 30 sessions (`PROMOTION_MAX_READ_AGE_SESSIONS`). Choices: (a) S4 and S6 do not pause
   on the ATR multiple and do not block its adoption (both arms share the exit, so a change hits both;
   each leg records its multiple at open); (b) they wait for S2 to settle, as S5 does (slower: likely
   mid-2027); (c) keep the block and accept S2's adoption expiring. **Recommended: (a) for S4 and S6,
   decided in each D2 plan with a dated note before activation; S5 waits for S2 (already in D1).**
3. **Undefined bootstrap draws in M1.** A draw with no trip in one group is undefined. **Recommended:**
   drop it and count it; if more than 1% are undefined, the module is UNDERPOWERED. At 60+ trips over
   20+ weeks this should not happen.
4. **S3's rule-arm paper sleeves after S3's shadow read freezes.** They keep entering today. Entries after
   the freeze enter no read. **Recommended: stop new sleeve entries once the shadow read is frozen,
   and keep managing the open ones to exit** — but that is a change to paper sleeve trading, so it waits
   for your OK and is not in D1 unless you say so.
5. **No peeking on the module-sleeve screens.** The Experiments rows, the Paper Outcomes panel and the
   sleeve drawer show each module's excess over the control on every trip, M1's sample included. M1's
   file says the script shows progress only, but does not say the screens must hide this. **Recommended:**
   until M1 is frozen, show those numbers over trips entered on or before 2026-11-27 only, labelled as
   seen data, plus M1's progress. The dynamic weights' machine input stays as it is.

## Operator answers (2026-11-27)
Status: **APPROVED** (2026-11-27), with these answers.
1. **Strict registered queue order: yes.** A head study that cannot activate holds the queue.
2. **S4 and S6 do not pause on the ATR multiple and do not block S2's adoption.** Fixed in each D2 plan
   with a dated note in the study file before activation. S5 still waits for S2 (D1).
3. **M1 bootstrap:** a draw with an empty group is dropped and counted; a module with more than 1% of
   draws dropped is UNDERPOWERED. Recorded as a dated note in `docs/experiments/m1_module_sleeves.md`
   before any M1 data is read (PR 1).
4. **After S3's shadow read freezes, its rule-arm paper sleeves stop new entries** and only manage their
   open positions to exit. This is a paper-trading change: it goes in PR 2 with the frozen-study rule, with
   a dated note in `docs/experiments/s3_entry_rules.md` and the RUNBOOK.
5. **Hide M1's sample until its read freezes.** The Experiments rows, the Paper Outcomes panel and the
   sleeve drawer show module-vs-control numbers only on trips entered by 2026-11-27, labelled as
   already-seen data; M1's verdict appears once frozen. PR 3. Any API endpoint that serves
   post-registration module excess hides it **server-side**, not only in the UI.
- The disclosures stay in M1's dated note: `signals/dynamic_weights.py` feeds sleeve excess into the live
  weights; the sleeves trade pre/post sessions; two context items (entries against plan, HMM regime
  share) are unmeasurable.
