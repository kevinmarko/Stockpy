# D2 / S5 implementation plan: shadow-ledger collection and read for S5 (trailing stop and time stop)

Status: **DRAFT, for operator review (2026-11-29).** No code is written until it is approved. The questions are
in section 13, each with a recommended answer.

The study is registered in `docs/experiments/s5_exit_rules.md` (signed off 2026-11-27, no data read). It is built
exactly as written. Where the text needs interpreting, section 11 says how, and those readings go into one dated
note in the study file before activation. The design is never changed here.

This plan follows the S4 and S6 plans and their PR split (`.claude/study_automation_d2_s4_implementation_plan.md`,
`.claude/study_automation_d2_s6_implementation_plan.md`, their four walkthroughs), and builds in from the start the
hard-stop cut and the collection stop that #1552 added to S4 and S6
(`.claude/batch_review_11_study_read_fixes_walkthrough.md`, finding 1).

## 1. Summary

**What S5 measures** (registration lines 7–19). Would main_pipeline's paper trades earn more per entry with
(B) a trailing stop or (C) a time stop added to the live exits than with the live exits alone? The live exits are
a signal exit (SELL, TRIM, RISK REDUCE, AVOID) and the fixed stop at entry − 2.5 × ATR(14)
(`execution/paper_entry_rules.py::evaluate_atr_stop`). The operator chose to test both (answer 3, line 19).

**Arms** (lines 29–51). Each treatment arm changes one rule from A.

| Arm | Exit rules (registration) | Role |
|---|---|---|
| A | signal exit, then the fixed 2.5 × ATR stop | control, the shadow replica of the live rule |
| B | signal exit, then a trailing stop at high-water mark − 2.5 × entry ATR | trailing |
| C | signal exit, then the fixed 2.5 × ATR stop, plus a time stop at 20 sessions | time stop |

- B's high-water mark starts at the entry price, is the highest dashboard `Price` on any cycle the leg was
  evaluated, only rises, and ignores a price outside the live bad-price guard (price / entry < 0.5 or > 2.0)
  (lines 39–47).
- C closes at the first cycle on or after the 20th NYSE session after the entry session (entry session = 0), at
  that cycle's row `Price`, with close reason `time_stop` (lines 48–51).
- While the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is not 2.5 the study opens no new legs (line 70).

**Metric** (lines 75–83). d_X,i = net return of arm X's leg − net return of arm A's leg, for X in {B, C}, after
the paper cost model (`rule_shadow.leg_returns`). An open leg at the read is marked at its last seen price (the S2
rule). Exploratory only: holding days, return per capital-day, the divergence rate, the 5th-percentile trade.

**Inference** (lines 85–100). Identical to S2: one entry paired across arms; cohort = the first 120 entries after
activation; mean d_X with a sign-flip (wild cluster) bootstrap over entry ISO weeks, 10,000 draws, seeded, one-sided
97.5% lower bound (Bonferroni over two arms); tail check of each arm's 5th-percentile trade against A's; `row_lost`
legs excluded and counted, flagged above 10% of an arm's legs.

**n and the stop** (lines 102–138). Planned n = 120 entries with at least 25 divergent pairs per arm. Read point:
the first cycle after entry 120 has opened its legs and every arm has at least 25 divergent pairs. Hard stop:
30 weeks after activation; an arm short of 120 entries or 25 divergent pairs is UNDERPOWERED. Before the read,
progress only. The read freezes once in `OUTPUT_DIR/rule_studies/s5_exit_rules_read.json`.

**Decision** (lines 140–159). Recommend X only if its lower bound is > 0 and its 5th-percentile trade is no worse
than A's; with both qualifying, the higher lower bound. B and C combined is not tested. Adoption is report-only
until a key exists (lines 150–157).

**Where S5 stands.** `execution/rule_studies.py::STUDY_QUEUE[2]` (`s5_exit_rules`, position 3,
`waits_for=("s2_atr_stop",)`, `definition=None`). `rule_studies.collection_ready(q)` needs a definition whose kind
is in `SUPPORTED_KINDS`; that set gates collection, the report and promotion together, so the new kind and the
definition go in only in PR 2. Until then the queue reports `collection_not_built`.

**When it could start (assumption, not measured).** Strict queue order and `MAX_ACTIVE_STUDIES = 2`: S4 takes the
first free slot (S3's read, about late February 2027), S6 the second (S2's read, by its 2027-05-25 hard stop at the
latest). S5 needs a third slot (S4 or S6 freezing) and S2 settled. So mid-to-late 2027 at the earliest, and its
read about 30 weeks after that.

## 2. Collection design (PR 1)

### 2.1 Kind: new `KIND_EXIT_RULES = "exit_rules"`, reusing the exit machinery

S5 is an exit study in every way but one: its arms differ in the exit **rule**, not the ATR multiple. So it reuses
almost all of `KIND_EXIT`, under a new kind name.

| Need | Reused from `KIND_EXIT` (S2) | New |
|---|---|---|
| Legs from main_pipeline's entries, at the real fill and entry-snapshot ATR, in the entry's own session (pre/post too) | `plan_new_legs`, `late_open`, `entry_atr_from_indicators` | the per-arm state fields at open (2.4) |
| Phase-1 exits on the same row for every arm, extended sessions at the bid, `_MainDecisionQuotes`, `row_lost`, guard disclosure | the whole loop | a per-arm exit evaluator (2.5) |
| Pause while the live multiple is not 2.5 | the generic compare in `pause_reason` | nothing |
| Read: `entry_table`, `arm_pairs`, `divergent_count`, `shadow_agreement`, `sign_flip_lower_bound`, `_leg_net` (marks at `last_price`) | all of it | the hard-stop cut, the verdict order, exploratory fields (section 4) |
| Arms' rules | `arms` = ATR multiples | `exit_profiles` per arm |

**Why a new kind, not `KIND_EXIT` with an optional field.** Every runner that does not know `exit_profiles` would
run S5's B and C as copies of A (all three arms are 2.5), silently. A new kind makes every unupdated path skip S5
(`run_rule_shadow`'s `unsupported` list, the report, `run_all`), so the failure mode is "not collected", never
"collected wrong". It also keeps S2's code paths, identity and frozen read byte-identical. `derive_change` and the
read need kind branches anyway.

**New frozen dataclass `ExitArmProfile`** (next to `EntryArmProfile`): `trailing: bool = False`,
`time_stop_sessions: Optional[int] = None`. New `RuleStudy.exit_profiles: Mapping[str, ExitArmProfile]`, empty for
every other kind (refused on them, like `DEFERRAL_ONLY_FIELDS`). `definition_identity` and `freeze_identity` add
`exit_profiles` **for this kind only**, so no existing activation record or frozen read goes stale.

### 2.2 The S5 definition (`STUDY_QUEUE[2].definition`, set in PR 2)

| Field | Value | Source |
|---|---|---|
| kind | `KIND_EXIT_RULES` | |
| status / `start_date` | `STATUS_QUEUED` / None | the activation record supplies the start |
| arms | `{"A": 2.5, "B": 2.5, "C": 2.5}` | B trails at the live multiple (line 47); C keeps the fixed stop |
| `exit_profiles` | A `(False, None)`, B `(True, None)`, C `(False, 20)` | lines 31–51 |
| `control_arm` / `control_setting` | `"A"` / `PAPER_PIPELINE_ATR_STOP_MULTIPLE` | line 70 |
| `planned_entries` / `min_divergent` / `hard_stop_weeks` | 120 / 25 / 30 | lines 117, 128–131 |
| `min_shadow_agreement` / `min_comparable_closes` | 0.90 / 10 | line 166 |
| `one_sided_alpha` | 0.025 | line 96 (Bonferroni over two arms) |
| `bootstrap_draws` / `bootstrap_seed` | 10_000 / 20261127 | line 95; seed = registration date, reading 9 |
| `extra` | `{"record_settings": ("PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED", "RULE_STUDY_MAX_UNIVERSE_SYMBOLS"), "report_only": True}` | recorded in `controls_in_force`, never paused on |
| `arm_labels` (if the pending study-detail fix has landed, section 7) | A "fixed 2.5×ATR stop", B "trailing 2.5×ATR stop", C "fixed stop + 20-session time stop" | display only |

**Validation, `_validate_exit_rules_study`:** exactly arms A (control), B and C with equal multiples;
`control_setting` is the ATR key; A's profile is `(False, None)`; each treatment profile differs from A's in exactly
one field; `time_stop_sessions`, when set, is an int > 0; no `entry_profiles`, `baseline_settings` or
deferral / sizing / entry-only fields.

**Pause.** The generic compare already does what line 70 says: `control_setting_unavailable` on a missing value,
`control_setting_changed:...` when the live multiple is non-finite, <= 0 or differs from arm A's 2.5. No new pause
reason is needed (with the report-only answer; see 5.2 for the extra one an adoption key would need). A pause stops
new legs only; open legs keep their stored multiple (as S2's, not the live one) and still exit.

**`rule_study_promotion.control_keys(S5)`** = `{PAPER_PIPELINE_ATR_STOP_MULTIPLE}`, the exit-kind default. In
practice it blocks nothing: S2 has settled before S5 can activate (section 3).

### 2.3 Which legs open

`plan_new_legs` handles the kind as it does `exit`: for each main_pipeline long whose ET entry date is on or after
`start_date`, with no leg yet, in the entry's own ET session (else `late_open`), one leg per arm at
`avg_entry_price`, the real qty, the row `Market Cap` and the entry-snapshot ATR (`atr_source` as S2). It runs in
every paper session (regular, pre, post), as S2 has since its 2026-11-25 amendment. The 120-entry cap is applied in
the read. From the hard-stop instant the runner opens no new S5 legs (`_past_hard_stop` widened from
deferral + sizing to this kind; `summary["hard_stopped"]`).

### 2.4 Per-leg state

**High-water mark (B; stored on every S5 leg).** New nullable leg columns `high_water_price` (REAL),
`high_water_at` (TIMESTAMP) and `high_water_guard_skips` (INTEGER).
- **At open:** `high_water_price = source_entry_price`, `high_water_at = opened_at` (line 41: "starts at the entry
  price").
- **Which price raises it:** the price the leg was evaluated on this cycle, the same value phase 1 already passes
  to `mark_seen` as `last_price`: the dashboard row `Price` in the regular session, and the shared book's exit bid
  in pre/post (`ext_price_rows`), or main_pipeline's own decision-time bid on a name it held
  (`_MainDecisionQuotes`). Never the old-quote stop-check bid, never a `Price_Stop_Check` value, and never a price
  from a later cycle. Operator question 2 confirms the extended-session reading.
- **When:** only for a leg that is still open after this cycle's exit check and was priced (`seen`). A leg with no
  row, an unpriced extended leg, a NaN price or a leg that closed this cycle is not raised.
- **Guard:** a price with price / `source_entry_price` < `STOP_MIN_PRICE_RATIO` (0.5) or > `STOP_MAX_PRICE_RATIO`
  (2.0) does not raise the mark (line 44) and bumps `high_water_guard_skips` (a disclosure).
- **Lookahead-free by construction:** phase 1 reads `open_legs_frame` once at the cycle start, so cycle t's stop
  level uses the mark through cycle t − 1. The raise is written after the exit check. Because a new high can never
  be at or below its own stop, including or excluding P_t gives the same trigger; the order is still fixed and
  pinned by a test (section 8).
- **Write:** in the same transaction as the leg's `mark_seen` update (a new `high_water_ids` argument): one
  `UPDATE ... SET high_water_price = :px, high_water_at = :at WHERE id IN (...) AND status = 'open' AND
  (high_water_price IS NULL OR high_water_price < :px)`. Monotone, so re-running a cycle is a no-op. A failed write
  leaves both `last_price` and the mark at their old values (that cycle unobserved), never one without the other.
- All three arms store the mark (an outcome-free state; it lets the read check that A, B and C share one price path
  and gives the exploratory peak). Only B reads it for a stop.

**Time-stop clock (C; stored on C legs).** New nullable leg column `time_stop_due_date` (VARCHAR(10), ET date).
- **At open:** `nyse_session_after(entry_session_date, 20)`, where `entry_session_date = et_session_date(entry_ts)`
  (a post-market entry's session 0 is its own date) and the helper is new in `shared/market_hours.py`: step day by
  day, count each `is_nyse_trading_day(d) is True` (an NYSE half day counts as one session), return the 20th; None
  when any day reads None (calendar unavailable). Bounded loop, no network.
- **NULL:** recomputed at the start of each later phase 1 (`set_time_stop_due`, `WHERE time_stop_due_date IS
  NULL`). While NULL, C has no time stop that cycle (signal and fixed stop still run) and the summary counts
  `time_stop_calendar_unavailable`. Never guessed as weekdays.
- **Fires** on the first cycle with `et_session_date(now) >= due date`, in whatever paper session that is (operator
  question 3), and only with a usable price (2.5).
- Lookahead-free: the due date depends only on the entry date and the published calendar, never on data.

### 2.5 Exits per arm, each cycle

New pure function `evaluate_exit_rules_leg(leg, row, profile, *, session_date)` in `execution/rule_shadow.py`.
Phase 1 calls it for S5 legs and `evaluate_leg_exit` for every other leg (S2 to S6 unchanged).

| Arm | Order | Close reasons |
|---|---|---|
| A | signal, then fixed stop | `signal_*`, `stop_atr` (exactly `evaluate_leg_exit`) |
| B | signal, then the fixed level, then the trailing level | `signal_*`, `stop_atr` when the price is at or below A's level too, else `stop_trailing` |
| C | signal, then fixed stop, then time stop | `signal_*`, `stop_atr`, `time_stop` |

- **Trailing level** = `high_water_price − multiple × ATR`, with the live rule's ATR choice: the entry-snapshot ATR,
  else the current row ATR each cycle, else no stop (reading 4). The bad-price guard is checked on price /
  `source_entry_price`, exactly as `evaluate_atr_stop`. B's level is never below A's, so B can only tighten.
- Checking the fixed level first gives B the same close reason as A whenever both fire in one cycle, so S2's
  divergence rule (close reason or exit cycle, `_same_exit`) does not count a pair whose exits are identical.
- **Time stop** closes at the row `Price` only when it is usable and passes the bad-price guard; otherwise C holds
  and retries next cycle (operator question 4), counted as `time_stop_price_unusable`. It never needs an ATR, so a
  stop-ineligible C leg still time-stops.
- **Extended sessions:** all three arms are evaluated at the bid, as S2 is (registration line 180 carries S2's
  extended-session disclosures). An unpriced leg holds. The old-quote path
  (`PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED`, `ExtendedQuoteBook.peek_stop_exit`) closes a stop on the standing quote:
  widen its check from `close_reason == stop_atr` to `{stop_atr, stop_trailing}`, so B's stop is judged where A's
  is. A time stop never uses the old quote: it is not a stop live would send on a stale quote.
- **Guard disclosure:** `guard_blocked_stop` gets the trailing level for B, so a guard-held trailing stop is
  recorded (`guard_blocked_cycles`) like an ATR stop.
- `close_family` (agreement) is used only on arm A, so `stop_trailing` and `time_stop` need no family.

### 2.6 Store schema and migrations (`data/rule_shadow_store.py`)

- Four nullable columns on `rule_shadow_legs` in `_ADDED_COLUMNS`: `high_water_price` REAL, `high_water_at`
  TIMESTAMP, `high_water_guard_skips` INTEGER, `time_stop_due_date` VARCHAR(10). The existing idempotent
  `_migrate_added_columns` adds them on the next write. `FRAME_COLUMNS` and `_TS_COLUMNS` gain them; reads already
  select only the columns an older table has (a missing one reads as None), so a read-only store on an un-migrated
  DB keeps working. Every other study leaves them NULL.
- `_leg_values` accepts the two open-time values (finite and > 0 / a 10-character date, else NULL).
- New methods: `mark_seen(..., high_water_ids=())` (one transaction, 2.4), `bump_high_water_guard_skips(ids)`,
  `set_time_stop_due(leg_id, date_str)` (only while NULL).
- No new table: the state is nullable and belongs to one leg (registration line 177: "stored on the leg"). S4 and S6
  needed side tables only because of NOT NULL leg columns.

### 2.7 Runner, idempotency, fail-closed, isolation

**Order inside one cycle for S5:** phase 1 (due-date recompute → per-arm exits → `mark_seen` + mark raise →
`bump_missing`) → settling check → `pause_reason` → hard-stop check → `plan_new_legs` → `open_legs`. Every write
behind `_gate()`. A per-study `"exit_rules"` summary section counts: legs opened, marks raised, guard skips, time
stops fired, time stops waiting for a price, calendar-unavailable cycles, due dates recomputed. The summary stays in
`ctx.context_extras` and the logs, never on the card or the API before the freeze.

**Idempotency.** Legs are insert-or-ignore on `(study_id, arm, symbol, source_entry_ts)`; closes are guarded by
`status = 'open'`; the mark only rises; the due date is set only while NULL. Re-running a cycle changes nothing.

**Fail-closed table.**

| Missing | Effect |
|---|---|
| Dashboard row | `bump_missing`; `row_lost` after 3 sessions (dropped from pairs, counted) |
| Price NaN / extended bid unusable | no exit, no mark raise this cycle; a signal exit with no price closes unmeasured (S2) |
| Entry-snapshot ATR | current row ATR (live rule); with neither, A's and B's stops skip that cycle; C's time stop still runs |
| Live multiple unreadable | the study pauses (no new legs); open S5 legs use their stored multiple |
| Calendar | due date NULL, no time stop that cycle, counted, recomputed |
| Activation record unreadable | `activation_unreadable`: holds a slot, collects nothing (existing queue rule) |

**Isolation.** No order, no capital, no paper-account write, no `transactions_store` row: S5 legs never reach the
freeze count, `feature_freeze_status.py` or Kelly. `RuleShadowStep` still returns before the runner on a synthetic,
abandoned or `force_account` cycle. Extend `tests/test_rule_study_isolation_fixes.py`'s AST/source guards to the new
functions.

**Universe.** B and C exit no later than A (both rules only add exits), and A mirrors a held position, so S5 adds
almost no observe-only symbols. `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` is per study; the read discloses `row_lost` as S2's.

## 3. Why S5 waits for S2, and how activation and the control settings handle it

**Why.** S5's control (arm A) and B's trailing distance are both the 2.5 × ATR stop, and S2 exists to change that
number (2.0 or 3.5). If S5 collected while S2 could still adopt, an adoption mid-collection would pause S5 (the
generic compare) or mix legs run under two multiples. The registration puts S5 last for this reason (line 194) and
says "S5 reads against whatever S2 leaves" (line 186).

**How the queue does it today** (`execution/rule_study_queue.py::plan`). `waits_for=("s2_atr_stop",)` holds S5
with `waiting_for:s2_atr_stop (...)` until `is_settled("s2_atr_stop")`: S2's read frozen, and either nothing to
adopt or a terminal promotion row (applied, rolled back or expired). A refused or deferred S2 promotion is not
terminal; it ends at the latest as `expired`, 30 ET sessions after the read
(`PROMOTION_MAX_READ_AGE_SESSIONS`). S2's own adoption defers while S3 is unsettled (S3's `control_keys` include the
ATR key), so the chain is S3 → S2 → S5.

**The gap.** If S2 adopts 2.0, S2 settles, a slot frees, and the queue would activate S5 with arms at 2.5. The
generic compare would pause it from day one while its 30-week hard stop runs. The registration's remedy (lines
70–73) is a dated note that sets A's stop and B's trailing multiple (and so C's fixed stop) to the adopted value
**before any data**.

**What PR 2 adds (operator question 1).** For this kind, `plan()` also appends
`control_differs:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live> != registered <value>` when the definition's pause reason
is not None, so S5 is never activated into a pause. The operator then writes the dated note and a one-line PR that
sets all three arms to the adopted value; the queue activates S5 on its next pass. The activation record's
`controls_in_force` records the multiple in force. After activation the generic compare pauses S5 on any later
change (an S2 rollback included). RUNBOOK §3.30 says all this, and that an S2 ADOPT means an S5 dated note.

## 4. The read (PR 2)

**Where.** `_build_exit_rules_report` in `execution/rule_study_read.py`, dispatched from `build_report`. It is S2's
exit branch with the changes below. `scripts/rule_study_report.py::main` loads only the legs and the real closes,
as for S2. No stored-close marks: open legs are marked at `last_price` (line 80), so the read never pends on bars.

**Cohort.** The first 120 entries by `source_entry_ts`. At the hard stop it is cut there: only entries at or before
`hard_stop_instant` (00:00 ET on `start_date + ceil(7 × 30)` days) count, the rest are `post_stop_entries_excluded`
and disclosed (the #1552 S4/S6 rule, built in from the start). Collection stops at the same instant (2.3).

**Read point.** `len(entries) >= 120` and every treatment arm has >= 25 divergent pairs in the cohort (S2's
`divergent_count`, `row_lost` excluded), or the hard stop. Reading 6 and operator question 5 cover an optional
early read once every cohort leg is closed.

**Progress before the read point** (CLI, `--json`, card). Exactly the registered fields (line 133): entries, legs
per arm (open / closed / row_lost), divergent count per arm, shadow agreement, plus weeks elapsed, `read_point`,
`read_point_reason`, `hard_stop` and the guard disclosure S2 already shows. No d, mean, bound, p, verdict, per-arm
close reasons, time-stop count, high-water value or exit price. Pinned by a key-allowlist test.

**Verdicts per arm, in order (mirroring S4/S6):**
1. Agreement measurable and < 0.90: SHADOW_INVALID (every arm).
2. Cohort < 120 or the arm's divergent pairs < 25: UNDERPOWERED. This freezes even when the agreement is unavailable
   (the S4/S6 operator answer 3), so a short arm never holds the read open.
3. Agreement unavailable: pending (verdict None; the read does not freeze).
4. Lower bound > 0 and `_pct(net_X, 5) >= _pct(net_A, 5)`: ADOPT.
5. Otherwise KEEP (also when the inference is unavailable).

With two ADOPT arms, `recommended_arm` is the higher lower bound (S2's `max(adopt)`). `row_lost_warning` above 10%.

**Exploratory, at the read only:** mean holding days per arm, return per capital-day, the divergence rate, each
arm's 5th-percentile trade, the share of each arm's closes by `exit_session` (regular / pre / post), the time-stop
count, the mark-raise guard skips, and pairs whose A and B marks differ (a consistency check that should be 0).

**Freeze.** `freeze_or_load_read` writes `s5_exit_rules_read.json` once. New `EXIT_RULES_IDENTITY_KEYS =
("kind", "exit_profiles")` in `freeze_identity` and `_frozen_is_stale` (missing = stale). A pending S5 read hides its
results, as S3, S4 and S6 do (S2's does not). `read_pending_reason` gets a small branch for the kind.

## 5. Adoption

### 5.1 Recommended: report-only (`S_MANUAL`, as S4)

`derive_change` returns `(None, "manual_adoption_only: ...")` for the kind, so an ADOPT becomes `S_MANUAL`: nothing
written, no audit row, no alert, `ALLOWED_KEYS` stays at seven, no `DANGEROUS_KEYS` change, CLAUDE.md untouched.
The registration allows exactly this until a key exists (lines 150–157). `is_settled(S5)` stays False after an
ADOPT; nothing queues behind S5, and the RUNBOOK says so.

**Why not build the keys now (operator question 6).** A live trailing stop needs a high-water mark per real paper
position, kept every cycle: new persistent state on the paper account's side, plus a rule for positions already open
when the key flips (the registration's "re-prices every open position at once", line 156). S5 cannot read before
about 2028. Building that path now would be untested-by-use live exit code for an ADOPT that may never come (C is
likely UNDERPOWERED, section 9).

### 5.2 Alternative, if the operator wants keys now

- `settings.PAPER_PIPELINE_TRAILING_STOP_ENABLED: bool = False` and `PAPER_PIPELINE_TIME_STOP_SESSIONS: int = 0`
  (0 = off). Defaults are the control values, consistent with the default-on policy.
- `rule_study_promotion`: both in `ALLOWED_KEYS` (seven → nine), the bool in `_BOOL_KEYS`, the int in `_INT_CAP_KEYS`
  (0 = off); `derive_change(S5, "B") = Change(TRAILING, True, False)`, `(S5, "C") = Change(TIME, 20, 0)`.
- `shared/env_io.ALLOWED_KEYS`, and `settings_keysets.SAFETY_CRITICAL_KEY_REASONS` (so `DANGEROUS_KEYS`, matching
  every other promotion key, as S6 did). This triggers the full `make local-ci` gate.
- Live code in `main_orchestrator._execute_broker_orders`, next to `evaluate_atr_stops`, paper path only: the
  trailing level from a new `paper_position_high_water` table (keyed `(strategy_id, symbol, entry_ts)`, raised each
  cycle from the stop-evaluation price with the guard, seeded at the fill for new positions and at
  max(entry, current price) for positions open at the flip), and a time stop from `entry_ts` and the session helper,
  sent as an URGENT SELL with close reason `time_stop` / `stop_trailing` (and those reasons added to
  `execution.trade_context`). The advisory path and the Robinhood queue never read them.
- A new S5 pause reason `exit_rule_key_on:<key>` while either key is on (arm A would no longer replicate live), and
  both keys added to the `control_keys` of S4 and S6, whose arm-A legs replicate only the fixed stop.
- CLAUDE.md / AGENTS.md: "seven paper-only keys" → "nine".

## 6. Switch-on (PR 2)

`execution/rule_studies.py`: add `KIND_EXIT_RULES` to `SUPPORTED_KINDS` and set `STUDY_QUEUE[2].definition` (moved
from the PR 1 test file's `s5_definition()`, pinned equal by a test). It validates at import. After PR 2 the queue
reports S5 as `queued_behind:s6_sizing` and/or `waiting_for:s2_atr_stop`, then `waiting_for_slot`, and activates it
automatically (`RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`, on).

## 7. Webapp and the card (PR 2)

- **`pilots/rule_studies.py`:** S5 uses the exit progress block (S2's shape: entries, legs per arm, divergent,
  guard, agreement, read point) plus `hard_stop`. A `preregistered` branch adds `exit_profiles`; the frozen-file
  check compares `EXIT_RULES_IDENTITY_KEYS`. S2's `sample_eta` (entries) applies.
- **`pilots/rule_study_lab.py`:** the arm rows. The in-progress study-detail fix (worktree `/home/user/wt-23`,
  branch `study-detail-queued-studies`, uncommitted) adds a display-only `RuleStudy.arm_labels` and a
  `_LABELLED_KINDS = ("deferral", "sizing")` branch, and lets `compute_study_detail` find activated queued studies.
  If it merges first, S5 PR 2 sets `arm_labels` and adds the kind there, keeping `atr_stop_multiple` (2.5 is real
  for every S5 arm) with `differs_by` from the label. If not, PR 2 rebases onto it, or carries the S5 half and
  leaves the queued-study lookup to that PR. The Entries tab keeps the existing no-peek rule (per entry: which arms
  opened, and open / closed / lost counts; never which arm closed, a price, a return, a close reason or a mark).
- **`webapp/src/screens/RuleTests.tsx`:** the kind label ("Exit rules (trailing stop, time stop) against the fixed
  ATR stop, shadow ledger"); ArmTable rule labels from `exit_profiles` (A "2.5× ATR stop", B "2.5× ATR trailing stop
  from the high-water mark", C "2.5× ATR stop + 20-session time stop"); divergent pairs, lost share and the guard
  column as for S2; `ResultsTab`/`FrozenResults` accept the kind, labelled by rule rather than multiple;
  LiveSettingsCard: "paused on a change: arm A is 2.5".
- **`types.ts`** (`kind` union, `exit_profiles`), **`mock.ts`** (`s5Study`, `MOCK_RULE_STUDIES.lab_s5_active`; the
  default queue's S5 row no longer `collection_not_built`, an honest `waiting_for:s2_atr_stop` row and a
  `control_differs` fixture), **`RuleTests.test.tsx`** (no locked value leaks before the freeze; the
  `control_differs` reason renders).

## 8. PR split

### PR 1: collection (S5 stays `collection_not_built`)

**Code:**
- `execution/rule_studies.py`: `KIND_EXIT_RULES`, `ExitArmProfile`, `exit_profiles` (+ `EXIT_RULES_ONLY_FIELDS`),
  `_validate_exit_rules_study`, the identity keys for the kind.
- `shared/market_hours.py`: `nyse_session_after(d, n)`.
- `data/rule_shadow_store.py`: the four columns, `_leg_values`, `mark_seen(high_water_ids=)`,
  `bump_high_water_guard_skips`, `set_time_stop_due`.
- `execution/rule_shadow.py`: `_is_exit_rules_study`, `plan_new_legs` state fields, `evaluate_exit_rules_leg`, the
  trailing branch of `guard_blocked_stop`, the old-quote stop-reason set, the mark raise, the due-date recompute,
  `_past_hard_stop` for the kind, the summary section.
- `execution/rule_study_promotion.py`: nothing (the exit-kind `control_keys` default already covers it; a test pins
  it).

**Tests:**
- New `tests/test_rule_shadow_s5_exit_rules.py`:
  - three legs per entry, mark = entry price, C's due date set; pre and post entries in their own session;
    `late_open`; before-start; settling; no new legs from the hard-stop instant;
  - arm A gives the same exits as an S2 arm at 2.5 on the same rows (the replica check);
  - B: the mark ratchets; a fall of 2.5 ATR from the peak closes `stop_trailing`; a leg that never rose closes
    `stop_atr` in A's cycle; B never closes later than A (a seeded random-path property test);
  - the mark ignores a 0.4× and a 2.1× price and bumps the skip count; never falls; is not raised on a missing,
    unpriced or closing leg;
  - C: closes at the first cycle on or after the due date with `time_stop`; signal and fixed stop win first;
    across a weekend, Thanksgiving and its half day, and a post-market entry; calendar unavailable → NULL → later
    recomputed; an unusable or guard-failing price waits; no ATR still time-stops;
  - extended sessions at the bid; B's stop closes on the old quote where A's would; C's time stop never does;
  - the guard disclosure at B's trailing level;
  - pause on a live multiple != 2.5, and new legs resume when it returns;
  - a persist block leaves nothing half-written (`last_price` and the mark move together);
  - re-running a cycle is a no-op;
  - a mixed S2+S3+S4+S6+S5 cycle, with every other study's legs byte-identical with and without S5.
- **No-lookahead perturbation tests:**
  - run cycles 1..T on a price path, snapshot every S5 leg after cycle t, rerun with every price, ATR and
    `Action Signal` after t changed (spikes, crashes, exit signals): the state through t (mark, `high_water_at`,
    status, close reason, exit cycle, `net_ret`) is byte-identical;
  - cycle t's trailing level equals the mark stored before t (raising P_t to a new high never changes t's decision,
    and `evaluate_exit_rules_leg`'s returned level equals mark_{t−1} − k × ATR);
  - the due date is unchanged by any price perturbation.
- `tests/test_shared_market_hours.py`: the session helper (holidays, half days, n = 0, unknown calendar).
- Extend `test_rule_shadow_store.py` (migration of an old table, monotone raise, set-only-while-NULL, read-only on an
  un-migrated table), `test_rule_studies.py` (validation; S2's, S4's and S6's identities unchanged),
  `test_rule_shadow.py`, `test_rule_shadow_step.py`, `test_rule_shadow_extended_main_quotes.py`,
  `test_rule_study_isolation_fixes.py`, `test_rule_study_promotion.py` (`control_keys`).

**Docs:** a dated note in `docs/experiments/s5_exit_rules.md` (the section 11 readings, the seed, the operator
answers; nothing above the notes is edited); `docs/architecture/data-layer.md` (the leg columns),
`docs/architecture/execution.md` (the kind), `docs/architecture/testing.md`;
`.claude/study_automation_d2_s5_pr1_walkthrough.md`.

**Defaults changed:** none. `rule_shadow_legs` gains four nullable columns through the idempotent migration.

### PR 2: read, report-only adoption, switch-on

**Code:** `execution/rule_study_read.py`, `scripts/rule_study_report.py` (format branch: arms by rule),
`execution/rule_study_promotion.py` (`derive_change`), `execution/rule_study_queue.py` (`control_differs`),
`pilots/rule_studies.py`, `pilots/rule_study_lab.py`, `webapp/` (types, mock, screen, test),
`execution/rule_studies.py` (`SUPPORTED_KINDS`, `STUDY_QUEUE[2].definition`).

**Tests:** new `tests/test_rule_study_read_s5.py` (progress allowlist; read point; hard-stop cut and
`post_stop_entries_excluded`; UNDERPOWERED freezing with agreement unavailable; SHADOW_INVALID; ADOPT and KEEP;
two ADOPTs → the higher bound; `row_lost` warning; marks at `last_price`; alpha 0.025 and the seed; stale identity on
a changed profile; a pending read hides results; appending legs after the freeze changes nothing); updates to
`test_rule_study_promotion.py` (`S_MANUAL`, nothing written), `test_rule_study_queue.py` (waits for S2 in each
settled state, `control_differs`, activation → one shadow cycle opens three legs), `test_rule_study_report.py`,
`test_pilots_rule_studies.py`, `test_pilots_rule_study_lab.py`, `test_pilots_experiments.py`, `RuleTests.test.tsx`.
Each new read test is run once against origin/main's read code to show it fails there.

**Docs:** an S5 dated note (collection built, activatable, report-only); the README index row;
RUNBOOK §3.30 (S5's read; what to do on `control_differs`; that an S5 ADOPT is manual); `execution.md`, `testing.md`;
`.claude/study_automation_d2_s5_pr2_walkthrough.md`. CLAUDE.md / AGENTS.md: no change (no rule or key count moves;
only with 5.2).

**Defaults changed:** none, no new setting. Behaviour that changes on `git pull`: S5 becomes activatable behind S6.

## 9. Risks and cost per cycle

**Risks.**
- **C is likely UNDERPOWERED by its own numbers.** The registration assumes C diverges on about 15% of entries
  (line 113); 15% of 120 is 18, below the 25-divergent floor. C needs at least 21% to reach it. Reported, not
  changed (the registration calls this an honest answer, line 183).
- **Few week clusters.** The registration's pace is 4.4 entries a week (line 119). The S4 plan measured about 9 a
  session after the no-caps re-base (2026-11-25 to 11-27). At that pace 120 entries fill in about 3 weeks, so the
  bootstrap has 3–4 ISO-week clusters and the 97.5% bound is very coarse: an ADOPT would need a very large effect.
  The design is not changed here (operator question 7).
- **High-water write coupling:** the mark raise shares `mark_seen`'s transaction; a bug there would touch every
  study's `last_price`. Guarded by the mixed-cycle byte-identity test.
- **Unmodelled closures:** `holidays.NYSE` may miss an unscheduled closure, which would count as a session and
  bring a time stop one session early. Disclosed in the dated note.
- **Old-quote asymmetry, `Price_Stop_Check`, shadow vs real fills, re-entry, universe retention:** S2's disclosures,
  unchanged (line 180).
- **Pending study-detail fix:** merge order with `study-detail-queued-studies` (section 7).

**Cost per cycle.** Phase 1 gains three legs per open main_pipeline position while S5 collects (S2's settling legs
drain at the same time). Each evaluation is O(1) pure Python. The mark raise adds one UPDATE per priced symbol,
inside the existing `mark_seen` transaction. The due date is computed once per C leg (a loop over about 30 days,
cached calendar). No new query, no network, no bars. Everything stays inside `RuleShadowStep`'s `asyncio.to_thread`
and its `PIPELINE_STEP_TIMEOUT_SECONDS` bound. The read costs what S2's costs (no stored closes).

## 10. Verification gate per PR (recorded in the PR)

- **PR 1:** the targeted files above, plus the hook-mapped tests, zero failures; then
  `make local-ci ARGS="--profile quick"` (runtime code). No `DANGEROUS_KEYS`, `conftest.py` or dependency change,
  so the full `--profile pr` run is not required.
- **PR 2 (report-only):** the targeted files, `--profile quick`, `npm run --prefix webapp typecheck`, vitest, and a
  mock-mode `npm run dev` browser check of the S5 card and queue row (0 console errors).
  `scripts/rule_study_queue.py --status` shows S5's honest reason.
- **PR 2 with 5.2:** additionally the full `make local-ci` (`--profile pr`), because `DANGEROUS_KEYS` and live
  paper exits change; `tests/test_agent_docs_sync.py` for the CLAUDE.md edit; the default-off orders pinned
  byte-identical against origin/main's orchestrator.

## 11. Readings of the registration (one dated note before activation)

1. The kind is a new `exit_rules`, built on S2's machinery (2.1).
2. B's mark rises on the price the leg was evaluated at each cycle: the dashboard `Price` in the regular session,
   the exit bid in pre/post (question 2).
3. B checks the fixed level first, so it shares A's close reason when both fire in one cycle; `stop_trailing` only
   when the trailing level alone is crossed.
4. B uses A's ATR choice (entry-snapshot ATR, else the current row ATR). The registration says "entry ATR"; a leg
   without one would otherwise have no trailing stop while A still has a stop, a second difference.
5. C's due date is the 20th NYSE trading day after the entry's ET date; half days count; unknown calendar = no time
   stop yet, never weekdays. It fires in the first paper-session cycle on or after that date (question 3), at a
   usable, guard-passing price (question 4).
6. Divergence is S2's (`_same_exit`). An optional early read once every cohort leg is closed is question 5.
7. The hard stop counts 30 weeks from `start_date` (the ET day after activation), as S4 and S6; the cohort and
   collection are cut at that instant.
8. UNDERPOWERED freezes even when the agreement is unavailable (the S4/S6 answer 3).
9. The bootstrap seed is 20261127 (S5's registration date; the S4/S6 precedent). The registration names none.
10. A pending read hides its results until frozen.
11. Open S5 legs keep their stored multiple through a pause, as S2's do.

## 12. Where the registration and the code conflict

1. **Lines 70–73 vs the auto-queue.** The registration expects a human dated note before any data if S2 adopts;
   the queue would activate S5 as soon as S2 settles. Section 3 closes this with `control_differs` (question 1).
2. **Lines 117 and 113 vs each other:** C's assumed 15% divergence gives about 18 divergent pairs in 120 entries,
   under the registered 25. Not a code conflict; disclosed (section 9).
3. **Line 119's pace vs the measured pace:** clusters (section 9, question 7).
4. **Line 41 "entry ATR" vs the live stop's ATR fallback** (reading 4).
5. **Line 44's guard vs the trailing stop above 2× entry:** the live guard's upper band means no stop fires above
   2.0× entry, so B has no trailing stop there either (as A has no stop there). Disclosed, matching live.
6. **Lines 150 and 159 (six vs seven keys):** already corrected by the 2026-11-29 note; nothing to do.
7. **Line 3 "Queued 3rd behind S2 and S3"** vs the queue order S4 → S6 → S5 (line 4): the line names the active
   studies; no conflict in code.

## 13. Operator questions, with recommended answers

1. **If S2 adopts a different multiple, how does S5 take it?**
   - (a) The queue holds S5 (`control_differs`) until a dated note and a one-line definition PR set all three arms
     to the new value.
   - (b) S5 takes the multiple in force at activation automatically, recorded in `controls_in_force`, with the
     activation draft note as the dated note.
   **Recommended: (a).** It is what lines 70–73 say, keeps the definition identity honest (the arms are the values
   run), and costs one small PR at most.
2. **The high-water mark in pre/post: the exit bid (what the leg is evaluated and marked at), or the regular-session
   dashboard `Price` only?** **Recommended: the bid**, the price the leg is evaluated on, as `last_price` already
   is. It is the price a live trailing stop would see, and it is never above a real tradeable price.
3. **When does the time stop fire on the due date: the first cycle in any paper session (usually pre-market, at the
   bid), or the first regular-session cycle?** **Recommended: the first cycle in any session**, as the registration
   says ("the first cycle on or after") and as S2's legs exit in extended sessions. The read splits closes by
   session. Choose regular-only if pre-market spreads should not be charged to C.
4. **Should the time stop skip a price that fails the bad-price guard (hold and retry next cycle)?**
   **Recommended: yes.** It is the live stop's protection against an unadjusted split or a bad print; a time stop
   at such a price would book a fake loss.
5. **Freeze early once every cohort leg in every arm is closed or lost?** Nothing can change after that, so waiting
   for the hard stop only delays B's verdict while C stays short of 25. **Recommended: yes**, as S6's answer 3, with
   the short arm UNDERPOWERED. Decided from leg status only, never from returns. If no, the read waits for the
   hard stop as written.
6. **Adoption: report-only (5.1), or build the two paper-only keys and the live exit code now (5.2)?**
   **Recommended: report-only.** The registration allows it, the read is about a year and a half away, and a live
   trailing stop needs new per-position state. A key PR can follow an ADOPT.
7. **Pace and clusters.** At the measured pace the cohort spans 3–4 ISO weeks and the bound is very coarse. Do you
   want to consider a signed amendment before activation (for example a cohort spread over a minimum number of
   weeks)? **Recommended: build as registered now.** Decide on an amendment from the first sample-size table after
   S4 or S6 activates, before S5 activates and before any S5 data, as was done for S4.
8. **The readings in section 11:** approve them, recorded as one dated note, with the design unchanged.
   **Recommended: yes.**
