# D2 / S5 implementation plan: shadow-ledger collection, read and adoption keys for S5 (trailing stop and time stop)

Status: **REVISED to the operator's answers of 2026-11-29** (section 13). The new questions those answers raise are
in section 14, each with a recommended answer. No code is written until the plan is approved.

The study is registered in `docs/experiments/s5_exit_rules.md` (signed off 2026-11-27, no data read). It is built as
written, except for one operator decision that departs from the registration on purpose (answer 1: the multiple in
force at activation, section 3). That decision and the section 11 readings go into dated 2026-11-29 notes in the
study file before activation. Nothing above the notes is edited.

This plan follows the S4 and S6 plans and their PR split (`.claude/study_automation_d2_s4_implementation_plan.md`,
`.claude/study_automation_d2_s6_implementation_plan.md`, their four walkthroughs). It builds in from the start the
hard-stop cut that #1552 added to S4 and S6 and #1553 (9f4f6360) added to S2 and S3. Those PRs share the
`_cut_at_hard_stop` and `_hard_stop_disclosure` helpers in `execution/rule_study_read.py`, and S5 reuses them. It
also builds in the collection stop that #1552 added to S4 and S6.

## 1. Summary

**What S5 measures** (registration lines 7–19). Would main_pipeline's paper trades earn more per entry with
(B) a trailing stop or (C) a time stop added to the live exits than with the live exits alone? The live exits are a
signal exit (SELL, TRIM, RISK REDUCE, AVOID) and the fixed stop at entry − k × ATR(14)
(`execution/paper_entry_rules.py::evaluate_atr_stop`). The operator chose to test both (answer 3, line 19).

**Arms** (lines 29–51). Each treatment arm changes one rule from A. Under answer 1, k is the live
`PAPER_PIPELINE_ATR_STOP_MULTIPLE` in force at activation, written k_act below. The registration's k is 2.5.

| Arm | Exit rules | Role |
|---|---|---|
| A | signal exit, then the fixed k_act × ATR stop | control, the shadow replica of the live rule |
| B | signal exit, then a trailing stop at high-water mark − k_act × entry ATR | trailing |
| C | signal exit, then the fixed k_act × ATR stop, plus a time stop at 20 sessions | time stop |

- B's high-water mark starts at the entry price and is the highest evaluated price. It only rises, and it ignores a
  price outside the bad-price guard (price / entry < 0.5 or > 2.0) (lines 39–47).
- C closes at the first cycle on or after the 20th NYSE session after the entry session (entry session = 0), at that
  cycle's price, with close reason `time_stop` (lines 48–51).

**Metric** (lines 75–83). d_X,i = net return of arm X's leg − net return of arm A's leg, for X in {B, C}, after the
paper cost model (`rule_shadow.leg_returns`). An open leg at the read is marked at its last seen price (the S2 rule).
Exploratory only: holding days, return per capital-day, the divergence rate, the 5th-percentile trade.

**Inference** (lines 85–100). Identical to S2:
- one entry, paired across arms;
- cohort = the first 120 entries after activation;
- the mean of d_X with a sign-flip (wild cluster) bootstrap over entry ISO weeks, 10,000 draws, seeded, one-sided
  97.5% lower bound (Bonferroni over the two arms);
- the tail check: each arm's 5th-percentile trade against A's;
- `row_lost` legs excluded and counted, flagged above 10% of an arm's legs.

**n and the stop** (lines 102–138).
- Planned n: 120 entries, with at least 25 divergent pairs per arm.
- Read point: the first cycle after entry 120 has opened its legs and every arm has at least 25 divergent pairs.
- Hard stop: 30 weeks after activation. An arm short of 120 entries or 25 divergent pairs is UNDERPOWERED.
- There is no early read (answer 5).
- Before the read, progress only. The read freezes once, in `OUTPUT_DIR/rule_studies/s5_exit_rules_read.json`.

**Decision** (lines 140–159). Recommend X only if its lower bound is > 0 and its 5th-percentile trade is no worse
than A's. If both qualify, the higher lower bound wins. B and C combined is not tested. "Report-only until a key
exists" (line 150): answer 6 builds the keys, so an ADOPT is applied by the promotion (section 5).

**Where S5 stands.** It is `execution/rule_studies.py::STUDY_QUEUE[2]` (`s5_exit_rules`, position 3,
`waits_for=("s2_atr_stop",)`, `definition=None`). `collection_ready(q)` needs a definition whose kind is in
`SUPPORTED_KINDS`. That set gates collection, the report and promotion together, so the new kind and the definition
go in only in PR 2. Until then the queue reports `collection_not_built`.

**When it could start (an assumption, not measured).** Queue order is strict and `MAX_ACTIVE_STUDIES = 2`. S4 takes
the first free slot (S3's read, about late February 2027). S6 takes the second (S2's read, by its 2027-05-25 hard
stop at the latest). S5 needs a third slot (S4 or S6 freezing) and S2 settled. That is mid-to-late 2027 at the
earliest, with the read about 30 weeks later.

## 2. Collection design (PR 1)

### 2.1 Kind: new `KIND_EXIT_RULES = "exit_rules"`, reusing the exit machinery

S5 is an exit study in every way but one: its arms differ in the exit **rule**, not the ATR multiple.

| Need | Reused from `KIND_EXIT` (S2) | New |
|---|---|---|
| Legs from main_pipeline's entries at the real fill and entry-snapshot ATR, in the entry's own session (pre and post included) | `plan_new_legs`, `late_open`, `entry_atr_from_indicators` | per-arm state at open (2.4) |
| Phase-1 exits on the same row for every arm; extended sessions at the bid; `_MainDecisionQuotes`; `row_lost`; the guard disclosure | the whole loop | a per-arm evaluator (2.5) |
| Pause on a changed multiple | the generic compare in `pause_reason`, against k_act (section 3) | the key-on pause (5.4, PR 3) |
| Read: `entry_table`, `arm_pairs`, `divergent_count`, `shadow_agreement`, `sign_flip_lower_bound`, `_leg_net`, and since #1553 the hard-stop cut in `build_report`'s exit branch | all of it | verdict order and exploratory fields (section 4) |
| Arms' rules | `arms` = ATR multiples | `exit_profiles` per arm |

**Why a new kind, not `KIND_EXIT` with an optional field.**
- Any runner that doesn't know `exit_profiles` would run S5's B and C as copies of A, silently. With a new kind,
  every path that hasn't been updated skips S5 (the `unsupported` list in `run_rule_shadow`, the report, `run_all`).
  The failure mode is "not collected", never "collected wrong".
- S2's code paths, identity and frozen read stay byte-identical.

**New fields.**
- A frozen dataclass `ExitArmProfile(trailing: bool = False, time_stop_sessions: Optional[int] = None)`.
- `RuleStudy.exit_profiles`, and `RuleStudy.multiple_at_activation: bool = False`. Both are refused on other kinds
  (`EXIT_RULES_ONLY_FIELDS`).
- `definition_identity` and `freeze_identity` add `exit_profiles` and `multiple_at_activation` for this kind only,
  so no existing activation record or frozen read goes stale.

### 2.2 The S5 definition (`STUDY_QUEUE[2].definition`, set in PR 2)

| Field | Value | Source |
|---|---|---|
| kind | `KIND_EXIT_RULES` | |
| status / `start_date` | `STATUS_QUEUED` / None | from the activation record |
| arms | `{"A": 2.5, "B": 2.5, "C": 2.5}`: the registered nominal multiple, replaced by k_act on resolve (section 3) | lines 33–35 |
| `multiple_at_activation` | True | operator answer 1 |
| `exit_profiles` | A `(False, None)`, B `(True, None)`, C `(False, 20)` | lines 31–51 |
| `control_arm` / `control_setting` | `"A"` / `PAPER_PIPELINE_ATR_STOP_MULTIPLE` | |
| `planned_entries` / `min_divergent` / `hard_stop_weeks` | 120 / 25 / 30 | lines 117, 128–131 |
| `min_shadow_agreement` / `min_comparable_closes` | 0.90 / 10 | line 166 |
| `one_sided_alpha` | 0.025 | line 96 |
| `bootstrap_draws` / `bootstrap_seed` | 10_000 / 20261127 | line 95; seed = registration date (reading 9), independent of k_act |
| `extra` | `{"record_settings": ("PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", "PAPER_PIPELINE_TRAILING_STOP_ENABLED", "PAPER_PIPELINE_TIME_STOP_SESSIONS")}` | recorded in `controls_in_force`, never paused on (the two keys are paused on through 5.4) |
| `arm_labels` (once the study-detail fix in `/home/user/wt-23` lands, section 7) | A "fixed ATR stop", B "trailing ATR stop", C "fixed ATR stop + 20-session time stop" | display only, no number in the text |

**Validation (`_validate_exit_rules_study`).**
- Exactly arms A (the control), B and C, with equal multiples.
- `control_setting` is the ATR key.
- A's profile is `(False, None)`, and each treatment profile differs from A's in exactly one field.
- `time_stop_sessions`, when set, is an int > 0.
- No `entry_profiles`, `baseline_settings`, or deferral, sizing or entry-only fields.

### 2.3 Which legs open

`plan_new_legs` handles the kind as it handles `exit`.
- **Which positions:** each main_pipeline long whose ET entry date is on or after `start_date` and that has no leg
  yet, in the entry's own ET session (else `late_open`).
- **Each leg:** one per arm, at `avg_entry_price`, with the real qty, the row's `Market Cap` and the entry-snapshot
  ATR. `atr_multiple` is `study.arms[arm]`, which is k_act after resolve.
- **Sessions:** it runs in every paper session (regular, pre, post), as S2 has since its 2026-11-25 amendment.
- **Cohort cap:** the 120-entry cap is applied in the read.
- **Hard stop:** from the hard-stop instant the runner opens no new S5 legs. `_past_hard_stop` is widened from
  deferral and sizing to this kind, and `summary["hard_stopped"]` records it. S2 still collects past its stop
  (#1553 left that unchanged); S5 follows S4 and S6.

### 2.4 Per-leg state

**High-water mark (operator answer 2), stored on every S5 leg.** New nullable leg columns: `high_water_price`
(REAL), `high_water_at` (TIMESTAMP) and `high_water_guard_skips` (INTEGER).
- **At open:** `high_water_price = source_entry_price` and `high_water_at = opened_at`.
- **What raises it:** every evaluated price, which is the value phase 1 already passes to `mark_seen` as
  `last_price`:
  - in the regular session, the dashboard `Price`;
  - in pre and post, the shared book's exit bid (`ext_price_rows`), or main_pipeline's decision-time bid on a name it
    held (`_MainDecisionQuotes`).
- **What never raises it:** the old-quote stop-check bid, `Price_Stop_Check`, or any later cycle's price.
- **When:** only for a leg that is still open after this cycle's exit check and was priced (`seen`).
- **Guard:** a price whose ratio to `source_entry_price` is < 0.5 or > 2.0 doesn't raise the mark. It bumps
  `high_water_guard_skips` instead.
- **Lookahead-free:** phase 1 reads `open_legs_frame` once at the cycle start, so cycle t's stop level uses the mark
  through t − 1. The raise is written after the exit check. A new high can never sit at or below its own stop, so
  including or excluding P_t gives the same trigger. The order is still fixed, and a test pins it (section 8).
- **Write:** the raise runs in the same transaction as the leg's `mark_seen` (a new `high_water_ids` argument):
  `UPDATE ... SET high_water_price = :px, high_water_at = :at WHERE id IN (...) AND status = 'open' AND
  (high_water_price IS NULL OR high_water_price < :px)`.
  - The update only ever raises the value, so re-running a cycle is a no-op.
  - A failed write leaves both `last_price` and the mark unchanged.
- **Which arms:** all three arms store the mark, because it holds no outcome and lets the read check that the arms
  saw one price path. Only B uses it for a stop.

**Time-stop clock (C).** New nullable leg columns: `time_stop_due_date` (VARCHAR(10), an ET date) and
`time_stop_wait_cycles` (INTEGER; operator answer 4).
- **At open:** the due date is `nyse_session_after(et_session_date(entry_ts), 20)`, a new helper in
  `shared/market_hours.py`.
  - It counts each day with `is_nyse_trading_day(d) is True`; a half day counts as one session.
  - It returns None if any day reads None.
  - The loop is bounded and makes no network call.
  - A post-market entry's session 0 is its own date.
- **NULL due date:** it is recomputed at the start of each later phase 1 (`set_time_stop_due`, only while NULL).
  - Meanwhile C has no time stop; the signal exit and the fixed stop still run.
  - The cycle is counted as `time_stop_calendar_unavailable`.
  - The date is never guessed from weekdays.
- **When it fires (answer 3):** on the first cycle in any paper session with `et_session_date(now) >= due date`.
- **Price:** it needs a usable, guard-passing price. Otherwise C holds, `time_stop_wait_cycles` goes up by 1, and it
  retries next cycle (answer 4).
- **Lookahead-free:** the due date depends only on the entry date and the published calendar.

### 2.5 Exits per arm, each cycle

The pure evaluators live in `execution/paper_entry_rules.py`, next to `evaluate_atr_stop`, so the shadow and PR 3's
live code run the same functions:
- `evaluate_trailing_stop(entry_price, high_water, price, entry_atr, current_atr, multiple)`;
- `time_stop_due(entry_ts, sessions)`.

`execution/rule_shadow.py::evaluate_exit_rules_leg(leg, row, profile, *, session_date)` composes them for S5 legs.
Every other leg still goes through `evaluate_leg_exit`.

| Arm | Order | Close reasons |
|---|---|---|
| A | signal, then the fixed stop | `signal_*`, `stop_atr` |
| B | signal, then the fixed level, then the trailing level | `signal_*`; `stop_atr` when the price is at or below A's level too, else `stop_trailing` |
| C | signal, then the fixed stop, then the time stop | `signal_*`, `stop_atr`, `time_stop` |

- **Trailing level:** high-water mark − k_act × ATR.
  - The ATR is the live rule's choice: the entry-snapshot ATR, else the current row ATR, else no stop (reading 4).
  - The guard is checked on price / `source_entry_price`, as `evaluate_atr_stop` does.
  - B's level is never below A's.
- **Close reasons and divergence:** checking the fixed level first gives B the same close reason as A when both fire
  in one cycle, so S2's divergence rule (`_same_exit`) doesn't count identical exits.
- **Extended sessions:** all three arms are evaluated at the bid, as S2's are (registration line 180).
  - An unpriced leg holds.
  - The old-quote path closes on the standing quote for `{stop_atr, stop_trailing}`; today it does so for `stop_atr`
    only.
  - A time stop never uses the old quote.
- **Guard disclosure:** `guard_blocked_stop` takes B's trailing level.

### 2.6 Store schema and migrations (`data/rule_shadow_store.py`)

- **New columns:** six nullable columns on `rule_shadow_legs` in `_ADDED_COLUMNS`: `high_water_price`,
  `high_water_at`, `high_water_guard_skips`, `time_stop_due_date`, `time_stop_wait_cycles`, and `exit_session`
  (VARCHAR(8): the session of the close, for the read's exit-session split).
- **Migration and reads:** the existing idempotent `_migrate_added_columns` adds them. Reads select only the columns
  an older table has, so a read-only store on a DB that hasn't been migrated keeps working. Every other study leaves
  these columns NULL.
- **New methods:**
  - `mark_seen(..., high_water_ids=())`;
  - `bump_high_water_guard_skips`;
  - `set_time_stop_due`;
  - `bump_time_stop_wait`;
  - `close_leg(..., exit_session=)`.
- **No new table:** the state is nullable and belongs to one leg (registration line 177).

### 2.7 Runner, idempotency, fail-closed, isolation

**Order of one cycle for S5.** Phase 1:
1. Due-date recompute.
2. Per-arm exits.
3. `mark_seen`, with the mark raise.
4. Time-stop waits.
5. `bump_missing`.

Then the settling check → `pause_reason` → the hard-stop check → `plan_new_legs` → `open_legs`.
- Every write is behind `_gate()`.
- The `"exit_rules"` summary section holds counts only (legs opened, marks raised, guard skips, time stops fired or
  waiting, calendar-unavailable cycles).
- It stays in `ctx.context_extras` and the logs, never on the card or the API before the freeze.

**Idempotency.**
- Legs are insert-or-ignore on `(study_id, arm, symbol, source_entry_ts)`.
- Closes are guarded by `status = 'open'`.
- The mark only rises.
- The due date is set only while NULL.
- A wait bump is keyed to the cycle (`last_seen_at` already moves once per cycle; the bump runs in the same
  statement).

**Fail-closed table.**

| Missing | Effect |
|---|---|
| Dashboard row | `bump_missing`; `row_lost` after 3 sessions |
| Price NaN / extended bid unusable | no exit and no mark raise this cycle; a signal exit without a price closes unmeasured (as S2) |
| Entry-snapshot ATR | current row ATR; with neither, A's and B's stops skip; C's time stop still runs |
| Live multiple ≠ k_act or unreadable | paused, no new legs; open legs keep their stored k_act |
| Calendar | due date NULL, no time stop yet, counted |
| `controls_in_force` multiple unusable | `activation_unreadable` (holds a slot, collects nothing; section 3) |

**Isolation.**
- No order, no capital, no paper-account write, no `transactions_store` row. S5 legs never reach the freeze count,
  `feature_freeze_status.py` or Kelly.
- `RuleShadowStep` still returns early on a synthetic, abandoned or `force_account` cycle.
- `tests/test_rule_study_isolation_fixes.py` is extended to cover the new functions.

**Universe.** B and C never exit later than A, and A mirrors a held position, so S5 adds almost no observe-only
symbols.

## 3. Why S5 waits for S2, and the multiple in force at activation (operator answer 1)

**Why S5 waits.**
- S5's control and B's trailing distance are both the ATR stop multiple, which S2 exists to change. If S5 collected
  while S2 could still adopt, an adoption mid-collection would pause S5 or mix legs run under two multiples.
- The registration puts S5 last for this reason (line 194).
- `waits_for=("s2_atr_stop",)` holds S5 until `is_settled("s2_atr_stop")`: S2's read is frozen, and it has either
  nothing to adopt or a terminal promotion row (applied, rolled back or expired).
- S2's own adoption defers while S3 is unsettled, so the chain is S3 → S2 → S5. A refused or deferred S2 promotion
  ends at the latest as `expired`, 30 ET sessions after its read.

**The operator decision (2026-11-29): take the live multiple.** S5 activates with whatever
`PAPER_PIPELINE_ATR_STOP_MULTIPLE` is in force at activation. All three arms, and B's trailing distance, use it.
There is no `control_differs` queue condition. How the definition carries it:
- **Activation record:** `rule_study_queue.build_record` already records the control setting's live, effective value
  (runtime flags applied) in `controls_in_force`. Nothing new is needed there.
- **Resolve:** `rule_studies.resolve_queued`, for this kind (as for S6), sets `activation_controls` from
  `controls_in_force` and **replaces every arm's multiple with k_act** (`dataclasses.replace(..., arms={a: k_act for
  a in arms})`).
  - If the recorded value is missing, non-numeric, non-finite or <= 0, the entry resolves as `activation_unreadable`.
    It holds a slot and collects nothing, which is fail-closed.
- **The queue never activates S5 into that state.** For this kind only, `plan()` appends `control_unavailable:
  PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live>` while the live multiple is unusable (for example 0, stops off). This is
  not the dropped `control_differs` condition: any usable live value is taken.
- **Pause:** the generic compare then pauses S5 whenever the live multiple differs from k_act (S6's pattern, against
  the value at activation), including after an S2 rollback. Open legs keep k_act.
- **Identity:** `definition_identity` comes from the unresolved definition (nominal arms, `multiple_at_activation`),
  so it is stable before and after activation.
  - `freeze_identity` adds `multiple_at_activation` and k_act (`activation_multiple`).
  - The frozen read's `arms` are the resolved k_act.
  - `_frozen_is_stale` compares against the resolved study. The activation record is write-once, so that comparison
    is stable too.
- **Read, card and seed:**
  - The read, the CLI and the card show k_act from the resolved study.
  - Before activation the card shows "the live multiple at activation (now X)", never a fixed 2.5.
  - The webapp's arm labels carry no number (`${arms[arm]}×` from the payload).
  - The seed (20261127) doesn't depend on k_act.
  - The power math is unaffected: d is a difference of returns, not of multiples.

**Departure from the registration, recorded.** Lines 70–73 say that while the live multiple is not 2.5 no legs open,
and that a dated note would set the arms to S2's adopted value **before any data**. The operator chose to take the
value automatically. PR 1 adds a dated **operator-decision note (2026-11-29)** to `docs/experiments/s5_exit_rules.md`.
It records:
- the decision;
- that the arms still differ in one rule (all three share k_act);
- that the activation record and its draft note (`OUTPUT_DIR/rule_studies/s5_exit_rules_activation_note.md`) carry
  k_act, written before any data because collection starts the next ET day.

The registration text is not edited.

## 4. The read (PR 2)

**Where.** `_build_exit_rules_report` in `execution/rule_study_read.py`, dispatched from `build_report`. It is S2's
exit branch as #1553 left it, with the changes below.
- `scripts/rule_study_report.py::main` loads the legs and the real closes, as for S2.
- Open legs are marked at `last_price`, so the read never waits on stored bars.

**Cohort.** The first 120 entries by `source_entry_ts`.
- At the hard stop: `_cut_at_hard_stop(entries, hard_stop_instant)` keeps the entries made at or before the instant
  (00:00 ET on `start_date + ceil(7 × 30)` days).
- `_hard_stop_disclosure` adds `hard_stop_at`, `post_stop_entries_excluded` and the note, exactly as S2 to S6 do.
- Shadow agreement stays over every entry, as #1553 left it for S2.

**Read point (answer 5: no early read).** `len(entries) >= 120` and every treatment arm has >= 25 divergent pairs in
the cohort, or the hard stop. A complete, fully closed cohort with C short of 25 waits for the hard stop. That
delays B's verdict too, and is disclosed (section 9).

**Progress before the read point** (CLI, `--json`, card):
- shown: the registered fields (line 133): entries, legs per arm (open / closed / row_lost), divergent count per arm,
  shadow agreement; plus weeks elapsed, `read_point`, `read_point_reason`, `hard_stop`, S2's guard disclosure and
  k_act;
- not shown: d, mean, bound, p, verdict, per-arm close reasons, the time-stop count, high-water values, waits or exit
  prices;
- a key-allowlist test pins this.

**Verdicts per arm, in order (as S4 and S6):**
1. Agreement measurable and < 0.90: SHADOW_INVALID (every arm).
2. Cohort < 120 or the arm's divergent pairs < 25: UNDERPOWERED. This freezes even when agreement is unavailable.
3. Agreement unavailable: pending (no freeze).
4. Lower bound > 0 and `_pct(net_X, 5) >= _pct(net_A, 5)`: ADOPT.
5. Otherwise KEEP.

With two ADOPT arms, `recommended_arm` is the one with the higher lower bound. `row_lost_warning` is raised above
10%.

**Exploratory, at the read only:**
- holding days and return per capital-day;
- the divergence rate;
- each arm's 5th-percentile trade;
- closes by `exit_session`;
- the time-stop count and the sum of `time_stop_wait_cycles`;
- guard skips on the mark;
- pairs whose arms' marks differ (a consistency check that should read 0).

**Freeze.** `freeze_or_load_read` writes `s5_exit_rules_read.json` once.
- `EXIT_RULES_IDENTITY_KEYS = ("kind", "exit_profiles", "multiple_at_activation", "activation_multiple")`; a missing
  key counts as stale.
- A pending S5 read hides its results.
- `read_pending_reason` gets a branch for the kind.

## 5. Adoption: two paper-only keys and the live exit code (operator answer 6; PR 3)

### 5.1 The keys

| Key | Type / default | What an ADOPT writes | Live meaning |
|---|---|---|---|
| `PAPER_PIPELINE_TRAILING_STOP_ENABLED` | bool, False | B: `True` | main_pipeline paper positions also get a trailing stop at high-water mark − `PAPER_PIPELINE_ATR_STOP_MULTIPLE` × ATR |
| `PAPER_PIPELINE_TIME_STOP_SESSIONS` | int, 0 (off) | C: `20` (from `exit_profiles`) | close a main_pipeline paper position on the first cycle on or after its Nth NYSE session |

- **Why these keys:** one key per arm, so each ADOPT writes exactly one rule. The trailing distance reuses the live
  multiple, as the arm measured. Both defaults are the control (off), so paper behaviour is unchanged until an ADOPT.
  This matches the default-value policy for an adoption key, as with S6's `PAPER_PIPELINE_FLAT_PROBE_SIZING`.
- **Where they are added:**
  - `settings.py`: the field descriptions say "paper only; never the advisory path or the Robinhood queue", and the
    int validator requires >= 0;
  - `shared/env_io.ALLOWED_KEYS`;
  - `execution/rule_study_promotion.ALLOWED_KEYS` (seven → nine), with the bool in `_BOOL_KEYS` and the int in
    `_INT_CAP_KEYS` (0 = off);
  - `settings_keysets.SAFETY_CRITICAL_KEY_REASONS`, which puts both in `DANGEROUS_KEYS`. This follows S6's precedent
    and the operator's 2026-11-29 reading that the adoption rule's "never a `DANGEROUS_KEYS` key" means the
    real-money and live-execution keys and credentials.
  - The reason text says both change which main_pipeline paper trades close, and so the freeze count and the trades
    Kelly learns from.
- **Webapp:** the mock Feature Flags fixture and `MOCK_DANGEROUS_KEYS` gain both keys
  (`tests/test_feature_flags_registry.py::test_mock_ts_feature_flags_parity`).

### 5.2 Promotion code

- `derive_change(S5, "B") = Change(TRAILING, True, False)` and `derive_change(S5, "C") = Change(TIME, 20, 0)`.
- `_baseline_reason` gets an exit-rules branch, `_exit_rules_baseline_reason`. It refuses with `baseline_changed`
  when:
  - the live ATR multiple differs from `activation_controls` (the arm measured k_act);
  - the other S5 key is not at its control value (B and C combined was not tested);
  - either value is unreadable.
- **`control_keys`:**
  - `control_keys(S5)` = `{ATR, TRAILING, TIME}`.
  - Both new keys are also added to `control_keys` for the exit, deferral, sizing and entry kinds. Their arm-A legs
    model only the signal exit and the fixed stop, so an S5 adoption defers while S2, S3, S4 or S6 is unsettled.
    By S5's read, S2 and S3 have settled; S4 or S6 may not have.
- The audit row, the alert and `--rollback` come from the existing machinery. The ADOPT alert also lists the open
  positions the rule would close on its first cycle (section 14, question N2).
- After an applied adoption, `is_settled(S5)` waits on the terminal row (nothing queues behind S5).

### 5.3 The live paper exit path (`main_orchestrator._execute_broker_orders`)

**Where.** Next to the ATR stop (`evaluate_atr_stops`, about line 2706), for `own_pos` (main_pipeline only). This is
the paper broker path; the advisory path (`engine/advisory.py`) and the Robinhood queue never import or read the
keys, and an AST test pins that.

**Persistence.** A new table `paper_position_exit_state` on `PaperAccountStore`'s `Base`, in
`data/paper_account_store.py`.
- **Key:** unique on `(strategy_id, symbol, entry_ts)`, so a reopened position starts fresh.
- **Columns:** `high_water_price`, `high_water_at`, `guard_skips`, `time_stop_due_date`, `time_stop_wait_cycles`,
  `created_at`, `updated_at`.
- **Why a side table:**
  - `paper_positions` has a delicate migration history (`_migrate_paper_positions_schema`), and this state is per
    entry, not per symbol.
  - Its existing root-conftest isolation (`_isolate_paper_and_transactions_db_in_tests`) covers the new table, so
    `conftest.py` doesn't change.
- **Methods:**
  - `exit_state(strategy_id)`: one read, strict;
  - `seed_exit_state(rows)`: insert-or-ignore;
  - `raise_high_water(entries)`: rise-only UPDATE;
  - `set_time_stop_due`: only while NULL;
  - `bump_time_stop_wait`.

**Each cycle, with either key on.**
1. Read the state once, through `asyncio.to_thread`.
2. Seed a row for each held main_pipeline position that has none: the mark at `avg_entry_price` (line 41) and the
   due date from `time_stop_due(entry_ts, N)`.
   - A position held before the key flipped starts at its entry price. Its first evaluated price then raises the mark.
   - The path between its entry and the flip is never reconstructed from bars.
3. Evaluate, after the signal exits and the ATR stop, for positions neither has closed:
   - **trailing stop:** `evaluate_trailing_stop` on the stop-evaluation row, with the same ATR choice and guard as the
     ATR stop;
   - **time stop:** when `et_session_date(now) >= due` and the fill-usable price passes the guard; otherwise the wait
     is bumped (answer 4).
4. Send a triggered exit as a full URGENT SELL, routed exactly as the ATR stop: same `OrderManager`, risk gate, kill
   switch, `stops_sent` dedupe.
   - **Extended sessions:** a LIMIT a buffer below the bid. `ext_old_quote_exit = True` for the trailing stop only,
     never for the time stop, matching the shadow.
   - **Close reasons:** `stop_trailing` / `time_stop`. Both fit `paper_closed_trades.close_reason` (String(20),
     `_CLOSE_REASON_RE`).
   - **Decision context:** new `execution/trade_context.py` builders, with the level, the mark and the due date.
5. Raise the mark after evaluation, only for positions still held and priced.
   - The price is the fill-usable row `Price`; never the detection-only `Price_Stop_Check` bid. A stop-check bid may
     trigger the trailing stop but never raises the mark, matching the shadow (reading 12).
   - Writes go through `asyncio.to_thread`, behind `may_persist()` at write time (the same gate as the decision-log
     flush), so a synthetic or abandoned cycle writes nothing.

**Fail closed.**
- If the state is unreadable, there are no trailing or time stops this cycle. Signal exits and the ATR stop still run,
  and a telemetry warning is logged. The mark is never guessed.
- If the calendar is unknown, or the position's `entry_ts` is NULL (a legacy position), there is no time stop; it is
  counted and never guessed.
- If a write fails, the mark isn't raised this cycle (logged). The next cycle's stop is slightly looser, never
  tighter than measured.

**Keys off:** nothing is read or written. Orders are pinned byte-identical against origin/main's orchestrator.

**What it changes, on purpose, once adopted.** These closes are real main_pipeline paper trades. They count toward
the freeze count and Kelly like any live exit. Whether the stop re-entry cooldown applies is question N3.

### 5.4 Pauses while a key is on

- S5 pauses with `exit_rule_key_on:<KEY>` while either key is on during collection, after the generic compare.
  This is the `flat_probe_sizing_on` pattern from #1552: arm A would no longer replicate live.
- An ADOPT freezes the read first, so the study is already settling when the key flips.
- S4 and S6 are NOT paused while a key is on (operator, N1 = no, 2026-11-29): only an S5 adoption is deferred while they are unsettled.

## 6. Switch-on (PR 2)

- **Code:** `execution/rule_studies.py` adds `KIND_EXIT_RULES` to `SUPPORTED_KINDS` and sets
  `STUDY_QUEUE[2].definition` (moved from PR 1's test `s5_definition()`, pinned equal). It validates at import.
- **Queue states:** S5 then reports `queued_behind:s6_sizing` and/or `waiting_for:s2_atr_stop`, then
  `waiting_for_slot`. While the multiple is unusable it reports `control_unavailable`. It activates automatically.
- **Before PR 3 lands:** `derive_change` returns `manual_adoption_only` for the kind (S4's `S_MANUAL`, nothing
  written).

## 7. Webapp and the card (PR 2; key fixtures in PR 3)

- **`pilots/rule_studies.py`:**
  - S5 gets the exit progress block plus `hard_stop` and k_act;
  - a `preregistered` branch with `exit_profiles` and "multiple: in force at activation";
  - the frozen-file check against `EXIT_RULES_IDENTITY_KEYS`;
  - S2's `sample_eta` (it counts entries).
- **`pilots/rule_study_lab.py`:** the pending fix in `/home/user/wt-23` (`study-detail-queued-studies`, uncommitted)
  changes the study-detail page and the per-kind arm labels (`arm_labels`, `_LABELLED_KINDS`, and the lookup for
  activated queued studies).
  - S5 PR 2 rebases onto it once it merges.
  - It then adds the kind to the labelled kinds, keeping `atr_stop_multiple` (k_act is real for every S5 arm), with
    `differs_by` taken from the label.
  - If that fix is not merged when PR 2 is ready, PR 2 waits for it rather than duplicating it.
  - The Entries tab keeps the existing no-peek rule.
- **`webapp/src/screens/RuleTests.tsx`:**
  - the kind label;
  - ArmTable rule labels from `exit_profiles` with the multiple from the payload;
  - divergent pairs, lost share and the guard column as for S2;
  - `ResultsTab` / `FrozenResults` accept the kind;
  - LiveSettingsCard: "paused on a change from the value at activation (k_act)".
- **Data files:**
  - `types.ts`: the kind, `exit_profiles`, `multiple_at_activation`;
  - `mock.ts`: `s5Study`, `MOCK_RULE_STUDIES.lab_s5_active`, honest queue rows including `control_unavailable`;
  - `RuleTests.test.tsx`.
- **PR 3:** the Feature Flags fixture and `MOCK_DANGEROUS_KEYS`.

## 8. PR split, and the recommended order

**Order: PR 1 → PR 2 → PR 3.**
- S5 can start collecting after PR 1 and PR 2. PR 3 is not needed for that.
- PR 3 has to merge before S5's read, more than a year away. It is in the plan now so the keys exist when the read
  comes.
- PR 3's promotion half reads `exit_profiles` (PR 1). Its live exit code and store depend only on PR 1's shared
  evaluators.
- PR 3 can go in parallel with PR 2 once PR 1 is merged. It doesn't touch the read.

### PR 1: collection (S5 stays `collection_not_built`)

**Code:**
- `execution/rule_studies.py`: the kind, `ExitArmProfile`, `exit_profiles`, `multiple_at_activation`, validation,
  identity, and `resolve_queued`'s k_act replacement and `activation_controls`;
- `shared/market_hours.py`: `nyse_session_after`;
- `execution/paper_entry_rules.py`: `evaluate_trailing_stop`, `time_stop_due` (pure);
- `data/rule_shadow_store.py`: the columns and methods (2.6);
- `execution/rule_shadow.py`: the evaluator, mark raise, waits, due-date recompute, old-quote reason set, guard
  disclosure, `_past_hard_stop`, the summary section.

**Tests:**
- New `tests/test_rule_shadow_s5_exit_rules.py`:
  - legs and state at open; pre and post entries in their own session; `late_open`; settling; no legs after the hard
    stop;
  - arm A identical to an S2 arm at k_act (the replica check);
  - B: the mark ratchets; `stop_trailing`; a never-rose leg closes `stop_atr` with A; B never closes later than A
    (seeded random-path property test);
  - the mark: ignores 0.4× and 2.1× prices and bumps the skip count; never falls; not raised on a missing, unpriced or
    closing leg; raised from extended bids;
  - C: the time stop on the first cycle on or after the due date in any session; signal and fixed stop first; across
    a weekend, Thanksgiving and its half day, and a post-market entry; calendar unavailable → NULL → recomputed; an
    unusable or guard-failing price waits and bumps `time_stop_wait_cycles`; no ATR still time-stops;
  - old quote for B, never for C;
  - pause when the live multiple is not k_act;
  - persist block; re-run is a no-op;
  - a mixed S2+S3+S4+S6+S5 cycle, with the others byte-identical.
- **Lookahead perturbations:**
  - change every price, ATR and `Action Signal` after cycle t: every S5 leg's state through t is byte-identical;
  - cycle t's trailing level equals mark_{t−1} − k × ATR (a new high at t never changes t's decision);
  - the due date is unchanged by any price perturbation.
- `resolve_queued`: k_act = 2.0 resolves all arms to 2.0; an unusable recorded value gives `activation_unreadable`;
  the identity is unchanged by k_act.
- `test_shared_market_hours.py`: the session helper.
- `test_paper_entry_rules.py`: the two pure evaluators.
- Extend `test_rule_shadow_store.py`, `test_rule_studies.py` (S2, S4 and S6 identities unchanged), `test_rule_shadow.py`,
  `test_rule_shadow_step.py`, `test_rule_shadow_extended_main_quotes.py`, `test_rule_study_isolation_fixes.py`.

**Docs:**
- the 2026-11-29 operator-decision note (k_act, section 3) and the readings note (section 11) in
  `docs/experiments/s5_exit_rules.md`;
- `docs/architecture/data-layer.md`, `execution.md`, `testing.md`;
- `.claude/study_automation_d2_s5_pr1_walkthrough.md`.

**Defaults changed:** none. `rule_shadow_legs` gains six nullable columns.

### PR 2: read, card, switch-on

**Code:**
- `execution/rule_study_read.py`, `scripts/rule_study_report.py`;
- `execution/rule_study_promotion.py`: the temporary `manual_adoption_only`;
- `execution/rule_study_queue.py`: `control_unavailable`;
- `pilots/rule_studies.py`, `pilots/rule_study_lab.py` (after the wt-23 fix);
- `webapp/`;
- `execution/rule_studies.py`: `SUPPORTED_KINDS` and the definition.

**Tests:**
- New `tests/test_rule_study_read_s5.py`:
  - the progress allowlist and the read point;
  - no early read with a closed cohort short of 25 divergent;
  - the hard-stop cut and `post_stop_entries_excluded` (#1553's helpers);
  - UNDERPOWERED freezing with agreement unavailable, SHADOW_INVALID, ADOPT and KEEP, two ADOPTs;
  - the `row_lost` warning, marks at `last_price`, alpha and seed;
  - a stale identity on a changed profile or k_act;
  - a pending read hides results;
  - appending legs after the freeze changes nothing;
  - each new test run once against origin/main's read code to show it fails there.
- Updates to `test_rule_study_queue.py` (S5 waits for S2 in each settled state; activation at 2.0 opens legs at 2.0;
  `control_unavailable`), `test_rule_study_promotion.py`, `test_rule_study_report.py`, `test_pilots_rule_studies.py`,
  `test_pilots_rule_study_lab.py`, `test_pilots_experiments.py`, `RuleTests.test.tsx`.

**Docs:**
- the S5 dated note (collection built, activatable);
- the README index row;
- RUNBOOK §3.30 (S5's read, `control_unavailable`, k_act);
- `execution.md`, `testing.md`;
- the PR 2 walkthrough.

**Defaults changed:** none. S5 becomes activatable behind S6.

### PR 3: adoption keys and the live paper exit code

**Code:**
- `settings.py`, `shared/env_io.py`, `settings_keysets.py`;
- `execution/rule_study_promotion.py`: keys, `derive_change`, `_exit_rules_baseline_reason`, `control_keys` for every
  kind, docstring seven → nine;
- `execution/rule_studies.py`: the `exit_rule_key_on` pause (S5 only; N1 = no, operator 2026-11-29);
- `data/paper_account_store.py`: `paper_position_exit_state` and its methods;
- `execution/trade_context.py`: the context builders and close reasons;
- `main_orchestrator.py`: 5.3;
- `webapp/src/api/mock.ts`: flags and dangerous keys.

**Tests:**
- Orchestrator tests:
  - keys off: orders byte-identical;
  - trailing on: ratchet, stop, extended LIMIT and old quote;
  - time on: first cycle on the due date, guard wait, no old quote;
  - positions held before the flip;
  - unreadable state: no new stops, other exits intact;
  - synthetic and abandoned cycles write nothing;
  - the Robinhood queue and advisory untouched (AST).
- Store tests.
- Promotion: allowlist nine, B and C changes, rollback, `baseline_changed` on k_act or the other key, deferral while
  S4 or S6 is unsettled, `live_changed`.
- The S5 pause.
- The settings census, `env_io`, feature-flags parity, dangerous-key confirmation tests.
- `tests/test_agent_docs_sync.py`.

**Docs:**
- CLAUDE.md and AGENTS.md ("seven paper-only keys" → "nine", mirrored);
- RUNBOOK §3.30: the two keys, `--rollback`, the first-cycle effect;
- the S5 dated note (the adoption keys);
- `execution.md`, `data-layer.md`, `testing.md`;
- the PR 3 walkthrough.

**Defaults changed:** two new settings, `PAPER_PIPELINE_TRAILING_STOP_ENABLED=False` and
`PAPER_PIPELINE_TIME_STOP_SESSIONS=0`. Paper behaviour is unchanged until an ADOPT writes one of them.

## 9. Risks and cost per cycle

**Risks.**
- **C is likely UNDERPOWERED by its own numbers.**
  - The registration assumes C diverges on about 15% of entries (line 113). 15% × 120 ≈ 18 divergent pairs, below the
    floor of 25; C needs at least 21%.
  - With no early read (answer 5), B's verdict then waits for the 30-week hard stop even once the cohort has closed.
    This is disclosed, and the design is not changed (line 183 calls it an honest answer).
- **Few week clusters.**
  - The registration assumes 4.4 entries a week (line 119). The S4 plan measured about 9 a session after the no-caps
    re-base.
  - At that pace 120 entries fill in about 3 weeks: 3–4 ISO-week clusters, so a very coarse bound.
  - Built as registered (answer 7); any amendment is decided before activation.
- **k_act:** S5 may run at a multiple other than 2.5. The question is unchanged, but the registration's MDE and
  divergence-rate assumptions were made at 2.5.
- **Live exit code (PR 3) when an ADOPT is applied:**
  - It changes real paper closes, the freeze count and Kelly; the time stop can close every position past its due
    date in one cycle (question N2).
  - Mitigations: keys default off, typed confirmation, the full `--profile pr` gate, `--rollback`.
- **The mark raise shares `mark_seen`'s transaction.** A mixed-cycle byte-identity test guards it.
- **Unmodelled closures:** `holidays.NYSE` may miss an unscheduled closure, which brings a time stop one session early.
  Disclosed.
- **Unchanged from S2 (line 180):** the old-quote asymmetry, `Price_Stop_Check`, shadow vs real fills, re-entry,
  universe retention.
- **Merge order with the wt-23 fix** (section 7).

**Cost per cycle.**
- **Shadow:** three legs per open main_pipeline position while S5 collects, each evaluated in O(1). One extra UPDATE
  per priced symbol, inside `mark_seen`'s transaction. One due-date calculation per C leg. No new query, network call
  or bar read, all inside `RuleShadowStep`'s `asyncio.to_thread` and its timeout.
- **Live, with a key on:** one indexed read and one batched write per cycle, off the event loop. Keys off: nothing.
- **Read:** the same cost as S2's.

## 10. Verification gate per PR (recorded in the PR)

- **PR 1:**
  - the targeted files plus the hook-mapped tests, zero failures;
  - `make local-ci ARGS="--profile quick"`.
- **PR 2:**
  - the targeted files and `--profile quick`;
  - `npm run --prefix webapp typecheck`, vitest, and a mock-mode `npm run dev` browser check of the S5 card and queue
    row (0 console errors);
  - `scripts/rule_study_queue.py --status`.
- **PR 3:**
  - the targeted files;
  - the full `make local-ci` (`local_ci.py --profile pr`), because `DANGEROUS_KEYS` and live paper exit behaviour
    change;
  - typecheck and vitest (mock flags);
  - `tests/test_agent_docs_sync.py`;
  - keys-off orders pinned byte-identical against origin/main's orchestrator.

## 11. Readings of the registration (approved, answer 8; one dated 2026-11-29 note before activation)

1. The kind is a new `exit_rules`, built on S2's machinery (2.1).
2. B's mark rises on every evaluated price, the exit bid included in pre/post, behind the guard (answer 2).
3. B checks the fixed level first, so it shares A's close reason when both fire in one cycle.
4. B uses A's ATR choice (the entry-snapshot ATR, else the current row ATR).
5. C's due date is the 20th NYSE trading day after the entry's ET date. Half days count. An unknown calendar means no
   time stop yet, never a weekday count. It fires on the first cycle in any session on or after that date (answer 3),
   at a usable, guard-passing price, with waits counted on the leg (answer 4).
6. Divergence is S2's (`_same_exit`). There is no early read (answer 5).
7. The hard stop counts 30 weeks from `start_date`. The cohort is cut at that instant with #1553's helpers, and
   collection stops there.
8. UNDERPOWERED freezes even when agreement is unavailable.
9. The bootstrap seed is 20261127.
10. A pending read hides its results.
11. Open S5 legs keep their stored k_act through a pause.
12. The live trailing stop (PR 3) raises its mark only from the fill-usable price, as the shadow does.

## 12. Where the registration and the code conflict

1. **Lines 70–73 vs answer 1.** The registration pins 2.5 and asks for a dated note before any data. The operator
   chose to take the live multiple at activation (section 3), recorded as a dated operator-decision note.
2. **Lines 113 vs 117:** C's assumed divergence gives about 18 pairs, under 25. Disclosed.
3. **Line 119's pace vs the measured pace:** few clusters (answer 7).
4. **Line 41's "entry ATR" vs the live ATR fallback** (reading 4).
5. **The guard's upper band:** no stop of any kind fires above 2× entry, live or shadow.
6. **Line 156, "re-prices every open position at once":** with the keys, an adoption trails positions already open
   from their first post-flip price and can time-stop everything past its due date in one cycle (question N2).
7. **Lines 150 and 159:** the key counts. Seven today; PR 3 makes it nine, so another dated note is needed.

## 13. Operator answers (2026-11-29)

1. **If S2 adopts a new multiple:** take the live multiple at activation automatically, recorded in
   `activation_controls`; pause against that value; no `control_differs` condition. This departs from lines 70–73,
   and an operator-decision note records it.
2. **High-water mark:** raised by every evaluated price, including extended-hours bids, behind the guard.
3. **Time stop:** the first cycle in any session on or after the due date.
4. **Time stop at a price failing the guard:** skip and retry, with the delay counted on the leg.
5. **Early freeze:** no. Wait for 120 entries and 25 divergent pairs per arm, or the 30-week hard stop.
6. **Adoption:** build the two paper-only keys and the live exit code (PR 3), classified in `DANGEROUS_KEYS`, with
   the full gate.
7. **Pace and clusters:** build as registered; decide any signed amendment before activation from S4's or S6's first
   sample-size table.
8. **Section 11 readings:** approved, as one dated 2026-11-29 note, design unchanged.

## 14. New questions raised by the answers (each with a recommended answer)

- **N1. Pause S4 and S6 too while either new key is on?**
  - Their arm-A legs replicate only the signal exit and the fixed stop. A live trailing or time stop would lower their
    shadow agreement toward SHADOW_INVALID.
  - `control_keys` already defers an S5 adoption while they are unsettled. This would cover a hand-set key.
  - **Recommended: yes, in PR 3.** It is a one-line check per kind, the #1552 pattern.
- **N2. At adoption, what about open positions?**
  - Trailing: open positions start from their entry price and their first post-flip price.
  - Time stop: positions already past their due date close on the first cycle.
  - **Recommended: apply the rule as measured to every open position, and list in the ADOPT alert the positions the
    first cycle would close.** The alternative is to apply it only to positions entered after the flip, which is not
    what C measured.
- **N3. Does the stop re-entry cooldown (`PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`, keyed on `stop_atr` closes)
  also cover `stop_trailing` and `time_stop`?**
  - **Recommended: `stop_trailing` yes (it is a stop on a falling price), `time_stop` no.**
  - The shadow models no re-entry either way (S2 disclosure). The read can't measure this choice, so it is the
    operator's.
- **N4. The queue's `control_unavailable` hold** while the live multiple is unusable: S5 is never activated with
  nothing to take.
  - **Recommended: keep it.** It is not the dropped `control_differs` condition: any usable value is taken.

### 14.1 Operator answers to N1-N4 (2026-11-29)

- **N1: defer adoption only. Do NOT pause S4/S6 while a key is on.** This is NOT the recommendation. `control_keys`
  still holds an S5 adoption while S4 or S6 is unsettled. A key set by hand while S4/S6 collect is not guarded;
  PR 3's walkthrough and RUNBOOK §3.30 must say so (their shadow agreement can drift toward SHADOW_INVALID). Drop
  "S4/S6 if N1 is yes" from PR 3's `rule_studies.py` item. S5's own `exit_rule_key_on` pause stays.
- **N2: apply the rule as measured to every open main_pipeline position,** with the ADOPT alert listing the positions
  the first cycle would close (as recommended).
- **N3: the cooldown covers `stop_trailing`, not `time_stop`** (as recommended).
- **N4: keep the narrow `control_unavailable` hold** for S5 (as recommended).
