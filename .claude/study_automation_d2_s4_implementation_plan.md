# D2 / S4 implementation plan: shadow-ledger collection and read for S4 (extended-hours entries)

Status: **APPROVED (operator, 2026-11-28)**, with the answers at the end.

The study is registered in `docs/experiments/s4_extended_hours_entries.md` and is built exactly as written. Where the text needs interpreting, this plan says how (section 6); those readings are recorded as a dated note in the study file before activation.

## 1. Context and goal

S4 sits at queue position 1 (`execution/rule_studies.py::STUDY_QUEUE`, `definition=None`).

**What "built" means.** `rule_studies.collection_ready(q)` is true when two conditions hold:
1. `q.definition` is set, and
2. its kind is in `SUPPORTED_KINDS`.

`SUPPORTED_KINDS` gates three things at once: collection (`run_rule_shadow`), the report (`scripts/rule_study_report.py::main`) and promotion (`rule_study_promotion.run_all`). So the kind is added only in PR 2, together with the definition, once all three exist.

**When it starts.** Activation is automatic (`RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`, on) when a slot frees. Today:
- S2 is at 35/100 entries.
- S3 is at 1/60 sessions; its read point is around late February 2027.

**Pace.** Measured on the live DB, 2026-11-25 to 11-27 (three sessions, including a half day): main_pipeline took pre 1, post 0 and regular 27 entries.
- At about 2 extended entries a week, the 80-entry cohort takes about 40 weeks, which is also the hard stop.
- The read will likely fire at the hard stop with 50–80 entries.
- The design is not changed. It is revisited only by an operator-signed amendment, and only if the first sample-size table after activation shows fewer than about 1 entry a week.

## 2. Design (collection)

### 2.1 New kind
- **`KIND_DEFERRAL = "deferral"`** in `execution/rule_studies.py`.
  - `exit` would open B at A's price.
  - `entry` lets arms choose their own entries.
  - S4 needs a paired A leg now and a B leg later, which may never open. Neither existing kind fits.
- **New `RuleStudy` fields** (deferral only), included in `definition_identity` and `freeze_identity`:
  - `min_usable_pairs` = 40
  - `min_effect` = 0.005 (the registration's "+0.5 points" is in percent; `net_ret` is a fraction)
- **S4 definition:**

  | Field | Value |
  |---|---|
  | kind | `KIND_DEFERRAL` |
  | status | `STATUS_QUEUED` |
  | `start_date` | None |
  | arms | `{"A": 2.5, "B": 2.5}` |
  | `control_arm` | `"A"` |
  | `control_setting` | `"PAPER_PIPELINE_ATR_STOP_MULTIPLE"` |
  | `planned_entries` | 80 |
  | `hard_stop_weeks` | 40 |
  | `min_divergent` | 1 |
  | `min_shadow_agreement` | 0.90 |
  | `min_comparable_closes` | 10 |
  | `one_sided_alpha` | 0.05 |
  | `bootstrap_draws` | 10_000 |
  | `bootstrap_seed` | 20261127 |
  | `extra` | `{"record_settings": ("ENTRY_DECISION_LOG_ENABLED",), "report_only": True}` |

  The arms are static and are never read as a stop; they are kept for the identity and stale checks. `control_setting` is recorded only and never paused on. `min_divergent` is unused by this kind (the validator requires > 0).
- **`_validate_deferral_study`:** exactly arms A and B with equal values, the deferral fields present, no `entry_profiles` and no `baseline_settings`.
- **`_deferral_pause_reason`** runs before the generic control compare.
  - It pauses on `ENTRY_DECISION_LOG_ENABLED is not True` (`entry_decision_log_off`).
  - It pauses on a live ATR multiple that is missing, non-finite or <= 0 (`control_setting_unavailable`).
  - It never pauses on a changed multiple (D1 operator answer 2).
- **`rule_study_promotion.control_keys(study)`** returns `frozenset()` for a deferral study, so S4 never blocks S2's adoption (D1 answer 2).

### 2.2 Storage
- **New table `rule_shadow_deferrals`** in `data/rule_shadow_store.py`, on the same `Base`, so the existing `create_all` creates it. It is a separate table because a pending or cancelled B has no entry price, and `rule_shadow_legs.source_entry_price` is NOT NULL (CONSTRAINT #4: no placeholders).
- **Columns:**
  - `id`, `study_id`, `symbol`, `source_entry_ts` (naive UTC, A's real `entry_ts`; unique on `(study_id, symbol, source_entry_ts)`)
  - `decision_session` (`pre`/`post`), `decided_at`, `decision_cycle_id`, `decision_price`, `ext_spread_bps` (nullable)
  - `target_session_date` (ET date; NULL until the calendar is known)
  - `status`, one of:
    - `pending`, `opened`
    - `deferred_cancelled` or `a_exited_first`: B's return is 0 and the pair is kept
    - `a_lost`, `b_unpriced` or `b_missed_session`: the pair is dropped and counted
  - `resolved_at`, `resolved_cycle_id`, `b_action_signal`, `b_pre_macro_signal`, `b_price`, `b_cycle_started_at`, `created_at`
- **Store methods.** Writes raise on failure; reads take `strict`.
  - `open_legs_and_deferrals(...)`: ONE transaction for the A leg and its deferral row.
  - `resolve_deferral(id, status, ..., b_leg=None)`: ONE transaction for the B-leg insert and `UPDATE ... WHERE status='pending'` (idempotent).
  - `pending_deferrals(study_id)`: indexed on `(study_id, status)`.
  - `read_deferrals(study_id)`.
- **B legs** go in `rule_shadow_legs`, with `source_entry_ts` set to A's entry time (the pair key) and `opened_at` set to B's open time. `close_leg` measures a deferral B leg's `holding_days` from `opened_at`.
- **Spread at entry is not recorded today.** Add a nullable REAL column `ext_spread_bps` to `data/entry_decision_store.py`: `_ADDED_REAL_COLUMNS`, `FRAME_COLUMNS`, `EntryDecision` and `write_cycle`.
  - `main_orchestrator._execute_broker_orders` keeps `_q.spread_bps` from the asks and sets `fields["ext_spread_bps"]` only in an extended session.
  - This is log-only; order behaviour does not change.
- **New `EntryDecisionStore.taken_decisions(trading_date, symbols, strict=True)`:** one indexed query.

### 2.3 Identifying an S4 entry and opening arm A
New phase-2 branch in `execution/rule_shadow.py::run_rule_shadow`, after `_settling` and `pause_reason`: `plan_deferral_entries(...)`.
- **When:** only when `paper_session in ("pre","post")`. Arm A must open in its decision's own session; otherwise the entry is skipped and counted as `late_open`.
- **Which positions:** main_pipeline long positions whose `entry_ts` falls inside today's `paper_session_window(now, session)`, with an ET date on or after `study.start_date` (else `before_study_start`), and not already keyed.
- **Decision match:** the latest taken `entry_decisions` row with the same `trading_date` and `decided_at <= entry_ts + 1 s`.
  - Its session must be `pre`/`post` and equal the current session. A `regular` or None session means not S4 (skipped silently).
  - No match is `decision_unmatched`; rows with conflicting sessions are `decision_ambiguous`. Both are skipped and counted.
- **Arm A leg:**
  - `source_entry_price` is the position's `avg_entry_price` (the real fill); `qty` from the position; `market_cap` from the row.
  - `entry_atr` from `entry_atr_from_indicators`; `atr_source` as in `plan_new_legs`.
  - `atr_multiple` is the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` at open, recorded per leg.
  - The leg is written with its deferral row, behind ONE `_gate()`.
- **B's target session:**
  - A pre entry targets the same ET date.
  - A post entry (including the 13:00–17:00 half-day post window) targets the next date where `shared.market_hours.is_nyse_trading_day(d) is True`.
  - An unavailable calendar stores NULL and is recomputed later. It is never guessed.
- **Cohort:** the cap of 80 is applied in the read (the first 80 A legs by `source_entry_ts`). Collection keeps opening legs until the read freezes; then `_settling` stops it.

### 2.4 Opening B (regular cycles only)
For each pending row, in order:
1. **A not open at the start of the cycle.** If A closed in an earlier cycle, the row is `a_exited_first` (B return 0). If A was lost, the row is `a_lost` (dropped). An A exit in THIS cycle's phase 1 is not "before B would open".
2. **The cycle's ET date is past `target_session_date`:** `b_missed_session` (dropped, counted).
3. **No-lookahead guard.** B opens only if the cycle started at or after 09:30 ET on the target date (new kwarg `cycle_started_at` on `run_rule_shadow`, passed from `RuleShadowStep` via `_accepts_kwarg` as `ctx.started_at`; unknown means wait), and only if `now > decided_at`. PR 1 must check the data engine's quote-cache TTL: if a quote fetched before the open can be served after it, the guard becomes `started_at >= 09:30 + TTL`.
4. **The first such cycle with a usable `Price` row** (`exit_rows_by_symbol` first, then `rows_by_symbol`):
   - If an exit row is present, or `Action Signal` (upper-cased) is not in {BUY, STRONG BUY}, the row is `deferred_cancelled`.
   - Otherwise B opens:
     - `source_entry_price` is the row's `Price`; `entry_atr` and `atr_source` are A's; `qty` is A's; `market_cap` comes from this row.
     - `b_action_signal` and `Action_Signal_Pre_Macro` are stored.
   - A cycle where the name has no row, or the price is unusable, doesn't count.

Each resolution is one `_gate()` and one transaction. Pending B rows still resolve while the study is paused (they complete existing pairs), but not while it is settling.

### 2.5 Exits, the ATR multiple, row_lost
- A and B are ordinary open legs. Phase 1 applies unchanged: `evaluate_leg_exit`, extended-session bid pricing, `bump_missing`/`row_lost` and `guard_blocked_stop`.
- **Operator answer 1:** for deferral legs only, phase 1 evaluates the stop at the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` each cycle, through a leg copy. `atr_multiple` keeps the value at open for audit, and the read counts pairs that spanned a change. If the live value can't be read, there is no stop check that cycle; signal exits still run.
- S2 and S3 legs keep their stored multiple (guarded by `kind`).

## 3. The read (PR 2)
- **Where:** `execution/rule_study_read.py::_build_deferral_report`, dispatched from `build_report`. `scripts/rule_study_report.py::main` loads:
  - the legs and the deferral rows;
  - the real closes;
  - `_load_leg_closes` for marks;
  - `_load_entry_decisions` for a coverage count.
- **Progress only before the read point:**
  - extended entries counted;
  - legs per arm, by status;
  - weeks elapsed;
  - `read_point`;
  - the count of pending B rows.

  No d, mean, p, verdict, cancelled or exited-first count, or agreement rate. `pilots/rule_studies.py::_progress` gets the same deferral branch.
- **Read point:** the first daily run after (a) the 80th cohort entry's deferral is resolved and (b) every still-open cohort leg has a mark close. Or at the hard stop of 40 weeks from the activation `start_date`, when the cohort is every resolved entry and those still pending are dropped and counted.
- **Marks (the S3 rule):**
  - An open leg, or one that closed on the read day, is marked at the stored close of the last completed session before the read day, with exit cost via `leg_returns`.
  - That close must be later than the leg's entry instant. A post A entry needs the next session's close; until then the read pends.
  - A gap drops the pair (counted); a pending close makes the read pend. A `row_lost` on either leg drops the pair.
  - A cancelled or `a_exited_first` pair keeps B's return at 0.
- **Inference:**
  - d_i = B − A (fractions), with clusters by ET ISO week of A's `source_entry_ts`.
  - `sign_flip_lower_bound(d, weeks, alpha=0.05, draws=10_000, seed)` gives the one-sided p; a mirrored lower-tail p is used for the `extended_better` label only.
  - Tail check: `_pct(net_B, 5) >= _pct(net_A, 5)`.
- **Verdicts, in order:**
  1. Agreement measurable and < 0.90: SHADOW_INVALID.
  2. Usable pairs < 40: UNDERPOWERED. This freezes even when agreement is unavailable (operator answer 3).
  3. Agreement unavailable: pending.
  4. `mean_d >= 0.005`, p < 0.05 and the tail no worse: ADOPT. Report-only, `recommended_arm="B"`.
  5. Otherwise KEEP, with the `extended_better` sub-reason when `mean_d <= -0.005` and the mirrored p < 0.05.
- **Exploratory, at the read only:**
  - d split by session;
  - d split by `ext_spread_bps` (a median split, with unknowns counted);
  - the cancelled share and the exited-first count;
  - B's open lag;
  - pairs that spanned a multiple change;
  - the coverage line.
- **Freeze:** `freeze_or_load_read` writes `OUTPUT_DIR/rule_studies/s4_extended_hours_entries_read.json` once. `read_pending_reason` gets a deferral branch, and `_frozen_is_stale` compares the deferral identity keys.
- **Report-only adoption:** `rule_study_promotion.derive_change` returns `(None, "manual_adoption_only: ...")` for the deferral kind, so the decision becomes `S_MANUAL`, with nothing written and no audit row (the S3 arm H path). `ALLOWED_KEYS` is unchanged. `rule_study_queue.is_settled(S4)` stays False after an ADOPT; nothing waits on S4, and the RUNBOOK says so.

## 4. Interactions
- **S2 and S3 are unaffected.** S2 still opens its own legs on the same extended entries (separate `study_id`). Every new path is guarded by `kind == KIND_DEFERRAL`. A regression test runs a mixed S2+S3+S4 cycle.
- **The ATR multiple (D1 answer 2):** no pause, empty promotion control keys, the live multiple on both arms (answer 1 below), and the multiple at open recorded on each leg.
- **Settling** stops new A legs and B opens once the read is frozen; open legs still exit.
- **Synthetic, abandoned and dry-run cycles:** `RuleShadowStep` already returns early when `not should_persist(ctx) or ctx.force_account`, and every new write sits behind `_gate()`.
- **The freeze count and Kelly:** no orders and no paper account write. `ext_spread_bps` is a column in the decision log only. Extend `tests/test_rule_study_isolation_fixes.py`.
- **Performance:**
  - DB lookups happen only in extended cycles, and only for positions entered in the current window that aren't yet keyed.
  - Pending reads are indexed.
  - Everything already runs in `asyncio.to_thread`.
- **The universe:** a pending B always has an open A leg, or resolves without needing a row, so `_rule_study_leg_symbols` already keeps those symbols in the universe.

## 5. PR split

### PR 1: collection
S4 stays `collection_not_built`; tests inject the study and patch `SUPPORTED_KINDS`.

**Code:**
- `execution/rule_studies.py`: the kind, the fields, validation, `_deferral_pause_reason`.
- `data/rule_shadow_store.py`: the table and its methods.
- `data/entry_decision_store.py`: the column and `taken_decisions`.
- `main_orchestrator.py`: record `ext_spread_bps`.
- `execution/rule_shadow.py`: `plan_deferral_entries`, the B resolver, the per-kind live-multiple helper, `holding_days` from `opened_at`, and the `cycle_started_at` kwarg.
- `pipeline/production_steps.py::RuleShadowStep`: pass `cycle_started_at`.

**Tests:**
- New `tests/test_rule_shadow_s4_deferral.py`:
  - pre entry → A leg and a pending deferral, in one transaction;
  - regular-session or None-session entries, and entries before the start date, get nothing;
  - unmatched and ambiguous decisions;
  - `late_open`;
  - B opens on the first cycle at or after 09:30 with BUY; HOLD or an exit row cancels it;
  - A closed in an earlier cycle → `a_exited_first`; A closed in the same cycle → B opens;
  - post entry on Friday → Monday; Monday holiday → Tuesday; half-day post entry → next session;
  - B never opens the same evening or the next pre-market;
  - missed session → `b_missed_session`; calendar unavailable → stays pending;
  - a missing row waits;
  - a persist block leaves nothing half-written; synthetic cycles write nothing;
  - settling stops it;
  - a live-multiple change moves S4 stops but not S2's;
  - the mixed S2+S3+S4 cycle.
- **No-lookahead perturbation:** changing every dashboard price before B's open cycle leaves B's `source_entry_price` byte-identical.
- Extend:
  - `test_rule_shadow_store.py`
  - `test_entry_decision_store.py`
  - `test_rule_shadow_step.py`
  - `test_rule_studies.py`
  - `test_rule_study_isolation_fixes.py`

**Docs:**
- A dated note in the S4 file: D1 answer 2, the section 6 readings, the seed, the spread column, and the operator answers below.
- `docs/architecture/data-layer.md` and `docs/architecture/execution.md`.
- `docs/architecture/testing.md`.
- `.claude/study_automation_d2_s4_pr1_walkthrough.md`.

### PR 2: read, report-only adoption, switch-on
**Code:**
- `execution/rule_study_read.py`
- `scripts/rule_study_report.py`
- `execution/rule_study_promotion.py`
- `pilots/rule_studies.py`
- `execution/rule_studies.py`: add the kind to `SUPPORTED_KINDS` and set `STUDY_QUEUE[0].definition`.

**Tests:**
- New `tests/test_rule_study_read_s4.py`.
- Updates to `test_rule_study_promotion.py`, `test_rule_study_queue.py` (including an activation-to-shadow-cycle test), `test_rule_study_report.py` and `test_pilots_rule_studies.py`.

**Docs:**
- A dated note in the S4 file: collection built, activatable.
- The README index row.
- RUNBOOK §3.27 and a new §3.28.
- `docs/architecture/execution.md` and `docs/architecture/testing.md`.
- `.claude/study_automation_d2_s4_pr2_walkthrough.md`.

**Defaults changed:** none. There is no new setting. After PR 2, S4 activates by itself when a slot frees; each PR says so. `entry_decisions` gains a column through the idempotent migration.

## 6. Readings of the registration (one dated note before activation; approved)
1. "+0.5 points" is in percent, so the threshold is 0.005 in `net_ret` units.
2. "D <= −0.5 and p < 0.05 means extended is better" needs a lower-tail p. It is a label inside KEEP only.
3. The read point is reached when all cohort deferrals are resolved and every open leg is markable.
4. A post entry's A leg needs a close later than its entry. A leg that closed on the read day is marked by the S3 rule.
5. "First regular-hours cycle": a cycle started before 09:30 doesn't count, a cycle with no row or no price doesn't count, and a missed target session drops the pair.
6. An A exit in the same cycle as B's open is not "before".
7. "Action Signal" means the literal column (answer 2).
8. "The live ATR stop" on running legs means the live multiple each cycle (answer 1).
9. The bootstrap seed is 20261127.
10. "A's recorded spread" uses the new `ext_spread_bps` column, split at the median (exploratory).
11. `min_comparable_closes` is 10, as in S2.
12. Entries that are later dropped still count toward the 80.
13. Arm A opens only in its decision's own session; otherwise it is `late_open`.
14. Progress shows exactly the registered fields, with no agreement rate.

## Operator answers (2026-11-28)
1. **The stop multiple on running legs:** the live multiple each cycle, with the one at open recorded.
2. **B's re-check signal:** the literal `Action Signal`, as written. Cancels where `Action_Signal_Pre_Macro` was BUY are disclosed.
3. **UNDERPOWERED at the hard stop with agreement unavailable:** freeze as UNDERPOWERED.
4. **The readings in section 6:** approved, recorded as one dated note. Keep the registered design (80 entries, 40 weeks). Revisit only by a signed amendment, and only if the first sample-size table shows fewer than about 1 entry a week.
