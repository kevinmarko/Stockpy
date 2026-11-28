# D2 / S6 implementation plan: shadow-ledger collection and read for S6 (Kelly lower-bound weight vs flat probe weight)

Status: **APPROVED (operator, 2026-11-28)**. The operator's answers are at the end.

The study is registered in `docs/experiments/s6_sizing.md` and is built exactly as written. Where the text is ambiguous, this plan records how it is read (section 6), and those readings go into one dated note in the study file before activation.

This plan follows the S4 plan's structure and PR split: `.claude/study_automation_d2_s4_implementation_plan.md` and its PR 1 and PR 2 walkthroughs. Reuse its patterns.

## 1. Context and goal

S6 is `execution/rule_studies.py::STUDY_QUEUE[1]` (`s6_sizing`, position 2, `definition=None`). The queue order is strict: S4, then S6, then S5.

**What "built" means.** `rule_studies.collection_ready(q)` requires both of these:
- `q.definition` is set, and
- its kind is in `SUPPORTED_KINDS`.

`SUPPORTED_KINDS` gates collection, the report and promotion together. So the new kind and the definition go in only in PR 2. Until then S6 is `collection_not_built`.

**Activation.** S6 activates only after S4 has activated and a second slot frees. That makes late February to March 2027 the likely date (S3's read freezes around late February). Activation is automatic: `OUTPUT_DIR/rule_studies/s6_sizing_activation.json`, with `start_date` set to the next ET day. These are assumptions, not measurements: at about 9 entries a session the 100-entry cohort fills in 2–3 weeks, and at the registered 4.4 a week it takes about 23 weeks against a 26-week hard stop. The binding constraint is likely the count of divergent entries.

## 2. Design (collection)

### 2.1 Kind: new `KIND_SIZING = "sizing"`

None of the existing kinds fits:

| Kind | Why it doesn't fit |
|---|---|
| exit | It pauses on the ATR multiple, which breaks D1 answer 2. Its per-trade `net_ret` is the same at any weight, so d would always be 0. |
| entry | Its arms pick their own entries; S6 needs the real fill. |
| deferral | Arm B opens later, or never. |

Deriving S6 from S2's legs was also rejected. S2 stops opening legs once it freezes, and its legs keep a stored multiple, not the live one.

**New `RuleStudy` fields**, set only for the sizing kind and `None` for every other kind (like `DEFERRAL_ONLY_FIELDS`):
- `reference_equity` = 100_000.0
- `max_weight_ratio` = 1.25

Both go into `definition_identity` and `freeze_identity`, but only when `kind == KIND_SIZING`, so no existing activation record goes stale.

**Optional field `activation_controls: Mapping`**, default empty. `resolve_queued` fills it from the activation record's `controls_in_force` (via `dataclasses.replace`). It is not part of the identity.

**S6 definition** (`STUDY_QUEUE[1].definition`, set in PR 2):

| Field | Value |
|---|---|
| kind | `KIND_SIZING` |
| status | `STATUS_QUEUED` |
| `start_date` | None |
| arms | `{"A": 2.5, "B": 2.5}`: one shared exit, kept for identity only, never read as a stop |
| `control_arm` | "A" |
| `control_setting` | "PAPER_PIPELINE_PROBE_WEIGHT" |
| `planned_entries` | 100 |
| `min_divergent` | 25 |
| `hard_stop_weeks` | 26 |
| `min_shadow_agreement` | 0.90 |
| `min_comparable_closes` | 10 |
| `one_sided_alpha` | 0.05 |
| `bootstrap_draws` | 10_000 |
| `bootstrap_seed` | 20261127 |
| `reference_equity` | 100_000.0 |
| `max_weight_ratio` | 1.25 |
| `extra` | `{"record_settings": ("PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", "ENTRY_DECISION_LOG_ENABLED", "PAPER_PIPELINE_ATR_STOP_MULTIPLE", "KELLY_SAMPLE_START_DATE")}` |

**Validation: `_validate_sizing_study`.** It requires:
- exactly arms A (the control) and B, with equal multiples;
- `control_setting == "PAPER_PIPELINE_PROBE_WEIGHT"`;
- `reference_equity` finite and > 0, and `max_weight_ratio` finite and >= 1;
- no `entry_profiles`, `baseline_settings` or deferral fields.

**Pause: `_sizing_pause_reason`.** `pause_reason` dispatches to it before the generic compare. A pause stops new legs; open legs still exit. It pauses when:
1. `ENTRY_DECISION_LOG_ENABLED is not True` → `entry_decision_log_off`.
2. The live probe weight is missing, non-finite or <= 0 → `probe_weight_off`.
3. The live probe weight differs from `activation_controls["PAPER_PIPELINE_PROBE_WEIGHT"]` → `control_setting_changed:PAPER_PIPELINE_PROBE_WEIGHT=...` (operator answer 2).
4. The live ATR multiple is unusable → `control_setting_unavailable`.

It never pauses on a changed ATR multiple (D1 answer 2) or on the floor flag.

**`rule_study_promotion.control_keys(S6)`** = `frozenset({"PAPER_PIPELINE_PROBE_WEIGHT"})`. The ATR key is never in it, so S6 never blocks S2.

### 2.2 Sizing each arm's leg

Each entry gets two legs in `rule_shadow_legs` (`arm="A"`, `arm="B"`). Both legs:
- open at the position's `avg_entry_price` (the real fill) with the **real qty**;
- use the entry-snapshot ATR (`entry_atr_from_indicators`) and the same `atr_source`;
- take `market_cap` from the row;
- record `atr_multiple` = the live multiple at open.

Using the real qty on both legs makes r_i identical by construction (`TieredCostModel` has a capped per-share TAF). The weights are stored in a side table, not baked into qty.

**w_A** is the matched `entry_decisions` taken row's `effective_weight`, recorded with `kelly_target`, `sizing_source` (`kelly` / `probe` / `probe_floor`) and `regime_multiplier`.
- Matching reuses S4's rule, factored out of `plan_deferral_entries` into a shared `_match_taken_decision`: the latest taken row of that ET `trading_date` with `decided_at <= entry_ts + DEFERRAL_DECISION_SLACK`.
- Fail-closed skips, each counted: `decision_unmatched`, `decision_ambiguous`, `weight_unavailable` (missing or <= 0).
- Cross-check against the position's entry-snapshot `effective_weight`. A mismatch is counted as a disclosure; the snapshot is never the source.

**w_B** is the probe as live applies it (operator answer 1):
- If `sizing_source in {"probe", "probe_floor"}`, then w_B = w_A (d = 0).
- Otherwise w_B = `probe_weight_for_row(row, live_probe)` = base × min(`Regime_Multiplier`, 1). It is withheld (w_B = 0, with the reason recorded) on a Dual Momentum safe-asset row, on a regime or meta-label <= 0, or on unmeasured vol. The row is the same cycle's dashboard row: legs open only in the entry's own session, otherwise `late_open`.
- Move `main_orchestrator._probe_weight_for_row` into **new** `execution/paper_probe.py::probe_weight_for_row`. The orchestrator keeps `_probe_weight_for_row` as an alias, pinned by a test. `rule_shadow.py` stays off the orchestrator import chain.
- Arm B ignores the probe gross cap (shadow legs have no capital), and the read discloses this.

**No lookahead.** S6 never computes Kelly. w_A is the weight live sizing computed that cycle, from trades already closed when the cycle ran (`aggregate_kelly_lower_bound` inside `sizing_cycle_cache`), logged by `_rec(...)` before the rule-shadow step and copied at open. A later decision row is never matched. The S6 code path imports neither `sizing.kelly` nor the transactions store; an AST test pins this.

**Storage: new table `rule_shadow_sizing`** (in `data/rule_shadow_store.py`, same `Base`):
- **Key:** unique on `(study_id, symbol, source_entry_ts)`.
- **Columns:** `decision_id`, `decision_cycle_id`, `decided_at`, `session`, `kelly_target`, `sizing_source`, `regime_multiplier`, `w_a`, `probe_setting`, `w_b`, `w_b_reason`, `floor_on`, `snapshot_weight`, `atr_multiple_at_open`, `sizing_path` (nullable; operator answer 5), `created_at`.
- **Why a side table:** `_leg_values` turns a weight <= 0 into NULL, so a legitimate w_B = 0 can't live on the leg. Each leg's `weight` is still set when it is positive.
- **Methods:**
  - `open_legs_and_sizing(...)`: ONE transaction for both legs and the row.
  - `read_sizing(study_id, *, strict=True)`.
- `data/entry_decision_store.py::TAKEN_COLUMNS` gains `kelly_target`, `effective_weight`, `sizing_source` and `regime_multiplier`. The columns already exist, so no migration is needed.
- **Nothing is ever written to `transactions_store` or the paper account.**

**Sizing-path disclosure (operator answer 5, exploratory only).** Kelly lower bound vs vol-target ramp (`vol_target_postcut_ramp`): add a nullable log-only `entry_decisions` column, fed from an additive `evaluate_security` key. If this touches the column-schema parity tests (`config.COLUMN_SCHEMA`, the advisory column-coverage tests), drop it, record why, and disclose `sizing_source` counts only.

### 2.3 Runner (`execution/rule_shadow.py::run_rule_shadow`)

- **Kind check:** `_is_sizing_study`. `plan_new_legs` returns nothing for this kind (as for deferral).
- **Phase 2:** after `_settling` and `pause_reason`, call `_open_sizing_entries` → `plan_sizing_entries(...)`.
  - It runs in every session (regular, pre, post).
  - It takes positions whose ET entry date is on or after `start_date`, that aren't already keyed, and that were entered in the current session (otherwise `late_open`).
  - It runs one `taken_decisions` query, and only when there is a candidate.
  - Everything is written behind ONE `_gate()` in one transaction.
  - The 100-entry cohort cap is applied in the read.
- **Phase 1:** generalise `deferral_ids` into a "live-multiple" set covering deferral and sizing studies. S6 legs stop at the live multiple each cycle; if the multiple can't be read, there is no stop check that cycle, but signal exits still run. Holding time counts from `source_entry_ts`.
- **Summary:** a per-study `"sizing"` info section with entries opened, divergent opened, skips by reason, snapshot mismatches and errors.

## 3. The read (PR 2)

**Where:** `execution/rule_study_read.py::_build_sizing_report`, dispatched from `build_report`. `scripts/rule_study_report.py::main` loads:
- the legs and `read_sizing`;
- `_load_real_closes` (for agreement);
- `_load_leg_closes` (for marks);
- `_load_entry_decisions` (for the coverage count).

**Metric.** d_i = `reference_equity × (w_B − w_A) × r_i`, in dollars per $100k.
- r_i is arm A's leg `net_ret`. An open leg is marked by the S3/S4 rule (generalise `_deferral_mark` into `_mark_leg`).
- If B's `net_ret` differs from A's, A's is kept and the mismatch is counted.
- Entries with w_A = w_B have d = 0 and are included in the mean.

**Cohort.**
- The first 100 entries, by A's `source_entry_ts`, that have a sizing row.
- Dropped pairs still count toward the 100 and are themselves counted: `row_lost`, a mark gap, or an unreadable weight.
- "Divergent" means `|w_B − w_A| > 1e-9`.

**Inference.**
- Clustering is by ET ISO week (`_week_key`).
- The test is `sign_flip_lower_bound(d, weeks, alpha=0.05, draws=10_000, seed=20261127)`. Rule 1 is `lower_bound > 0`, as in S2.

**Read point.** The first daily run after all three hold: 100 cohort entries have legs, every cohort leg is closed or has a mark close later than its entry, and there are at least 25 divergent pairs. Otherwise, the hard stop at 26 weeks from the activation `start_date`.

**Progress before the read point.** Report and `pilots/rule_studies.py::_progress` show exactly: entries, legs per arm, divergent count, weeks elapsed, `read_point`. No d, mean, p, verdict or agreement rate.

**Verdicts, in order:**
1. Agreement measurable and < 0.90: SHADOW_INVALID.
2. UNDERPOWERED. It freezes in any of these cases (operator answer 3), even when agreement is unavailable:
   - at the hard stop, with a cohort < 100 or fewer than 25 divergent pairs;
   - early, as soon as the complete 100-entry cohort has fewer than 25 divergent pairs. This is decided from weights alone, never from returns.
3. Agreement unavailable: pending.
4. Σw_B > 1.25 × Σw_A over the cohort (all 100 entries' recorded weights): NOT_COMPARABLE, nothing recommended.
5. Rule 1 holds and `_pct(dollars_B, 5) >= _pct(dollars_A, 5)`, where dollars_X,i = 100k × w_X,i × r_i: ADOPT, `recommended_arm="B"`.
6. Otherwise KEEP, with a `kelly_better` sub-label when the mirrored bound on −d is > 0.

**Exploratory, at the read only:**
- mean weight per arm, the divergent share, d per unit of total weight;
- legs per probe value, and pairs that spanned an ATR-multiple change;
- `sizing_source` counts, the sizing-path split, and the snapshot-mismatch count;
- the coverage line.

**Freeze.**
- `freeze_or_load_read` writes `OUTPUT_DIR/rule_studies/s6_sizing_read.json` once.
- `SIZING_IDENTITY_KEYS` = `kind`, `reference_equity`, `max_weight_ratio`.
- A sizing branch in `read_pending_reason`, and the stale check in `_frozen_is_stale`.

**Adoption: a promotion key (operator answer 4).** PR 2 adds **new** `settings.PAPER_PIPELINE_FLAT_PROBE_SIZING: bool = False`.
- **Paper path only**, in `main_orchestrator._execute_broker_orders`, next to the probe floor.
  - When True, every main_pipeline paper BUY the live path would size (Kelly > 0, or the probe applies) is sized at `probe_weight_for_row(row, probe_weight)`, under the same guards and the `MAX_PORTFOLIO_GROSS` budget.
  - If the probe is off for the cycle (unknown closed-trade count, equity <= 0), the BUY is skipped as `flat_probe_unavailable` (fail closed).
  - The advisory and Robinhood paths never read it.
- **Promotion code:**
  - Add the key to `ALLOWED_KEYS` and `_BOOL_KEYS`.
  - `derive_change(S6, "B")` = `Change(key, True, False)`.
  - `_baseline_reason` gets a sizing branch: it refuses with `baseline_changed` if the live probe weight or the floor flag differs from `activation_controls`.
  - The entry-kind `control_keys` gains this key, so an S6 adoption defers while S3 is unsettled.
  - The audit row, the alert and `--rollback` come from the existing machinery.
- After adoption, `rule_study_queue.is_settled(S6)` waits on the terminal row.
- **Default False** is the working (control) value, consistent with the default-on policy. Each PR says so.

## 4. Interactions

- **S2, S3 and S4 are unaffected.** Every new path is guarded by `kind == KIND_SIZING`, and S6 has its own `study_id`. A regression test runs a mixed S2+S3+S4+S6 cycle.
- **ATR multiple (D1 answer 2):** no pause on it, and it is not in `control_keys`. Both legs use the live multiple each cycle, with the multiple at open recorded. A dated note in `s6_sizing.md` records this before activation (PR 1).
- **S3's regime floor**, if adopted, scales both arms equally. It is a shared input, so S6 doesn't block it.
- **Settling** stops new legs once the read freezes; open legs still exit.
- **Gates:** `RuleShadowStep` returns early when `not should_persist(ctx) or ctx.force_account`, and every write sits behind `_gate()`.
- **Freeze and Kelly isolation:** no orders and no writes to the paper account or `transactions_store`. Extend `tests/test_rule_study_isolation_fixes.py`. An adopted flat sizing would change paper dollar P&L, but not per-trade returns, so the Kelly sample is unaffected.
- **Performance:** one indexed query, and only on a cycle with a new, unkeyed position. Phase 1 gains two legs per entry. Everything runs in the existing `asyncio.to_thread` step.

## 5. PR split

### PR 1: collection (S6 stays `collection_not_built`)

**Code:**
- `execution/rule_studies.py`: the kind, the new fields, `activation_controls` via `resolve_queued`, validation, `_sizing_pause_reason`, and a live probe-weight helper.
- **New** `execution/paper_probe.py`.
- `main_orchestrator.py`: the alias only, no behavior change.
- `data/rule_shadow_store.py`: the table and its methods.
- `data/entry_decision_store.py`: `TAKEN_COLUMNS`, plus the sizing-path column if answer 5 holds.
- `execution/rule_shadow.py`: `plan_sizing_entries`, `_open_sizing_entries`, the shared decision matcher, and the live-multiple set.
- `execution/rule_study_promotion.py`: `control_keys` for the sizing kind.

**Tests:**
- New `tests/test_rule_shadow_s6_sizing.py`:
  - a Kelly entry opens two legs and a sizing row in one transaction, with w_A from the log and w_B = probe × min(regime, 1);
  - probe and probe-floor entries get w_B = w_A;
  - a probe withheld on a Kelly entry gives w_B = 0 with its reason;
  - unmatched, ambiguous and weight-unavailable entries, and `late_open`;
  - extended-session entries;
  - each pause reason, including a probe change against the activation value, and no pause on an ATR change;
  - a persist block leaves nothing half-written;
  - settling;
  - the mixed four-study cycle.
- **No-lookahead perturbation tests.** After open, each of these must leave the stored `w_a`, `w_b`, `kelly_target` and `probe_setting` byte-identical: adding closed trades to a fake transactions store; adding decision rows dated after `entry_ts + 1 s`; changing later cycles' Kelly Target, Regime_Multiplier and probe setting.
- An AST test that the S6 path never imports `sizing.kelly` or the transactions store.
- An isolation test: no `transactions_store` write, and the freeze count is unchanged.
- Extend `test_rule_shadow_store.py`, `test_entry_decision_store.py`, `test_rule_studies.py` and `test_rule_study_isolation_fixes.py`, and add the `paper_probe` alias pin test.

**Docs:**
- A dated note in `docs/experiments/s6_sizing.md` covering D1 answer 2, the section 6 readings (including the correction in reading 3), the seed and the operator answers.
- `docs/architecture/data-layer.md`, `execution.md`, `testing.md`.
- `.claude/study_automation_d2_s6_pr1_walkthrough.md`.

**Defaults changed:** none.

### PR 2: read, adoption key, switch-on

**Code:**
- `execution/rule_study_read.py`, `scripts/rule_study_report.py`.
- `pilots/rule_studies.py`, plus the webapp sizing branch (`types.ts`, `mock.ts`, `RuleTests.tsx`, as #1545 did for S4).
- `settings.py` and `main_orchestrator.py`: the flat-sizing branch.
- `execution/rule_study_promotion.py`: the key, `derive_change`, the baseline check, the entry-kind control key, and the docstring's "six" → "seven".
- `execution/rule_studies.py`: add the kind to `SUPPORTED_KINDS` and set `STUDY_QUEUE[1].definition`.
- `shared/env_io.py`: the new key in `ALLOWED_KEYS`.
- Optional: a weights-only pre-read replay that never produces a verdict.

**Tests:**
- New `tests/test_rule_study_read_s6.py`.
- Updates to `test_rule_study_promotion.py`: the allowlist, the derived change, rollback, `baseline_changed`, S6 never blocking S2, and S6 adoption deferring while S3 is unsettled.
- Updates to `test_rule_study_queue.py` (activation → one shadow cycle), `test_rule_study_report.py`, `test_pilots_rule_studies.py` and `RuleTests.test.tsx`.
- Orchestrator flat-sizing tests:
  - off by default: identical orders;
  - on: every BUY is sized at the probe;
  - Robinhood and advisory untouched.
- The settings census and `env_io` tests.

**Docs:**
- An S6 dated note: collection built, activatable, and the adoption key.
- The README index row.
- A RUNBOOK section on the S6 read and `--rollback` of the new key.
- `execution.md`, `testing.md`.
- The CLAUDE.md promotion bullet: it says "six paper-only `PAPER_PIPELINE_*` keys", which becomes seven (mirrored to AGENTS.md).
- `.claude/study_automation_d2_s6_pr2_walkthrough.md`.

**Defaults changed:**
- New `PAPER_PIPELINE_FLAT_PROBE_SIZING=False`, so paper behavior doesn't change.
- S6 becomes able to activate automatically, behind S4.

## 6. Readings of the registration (approved; one dated note before activation)

1. **Arm B is the probe as live applies it** (answer 1).
2. **Early UNDERPOWERED** freezes once the complete cohort has fewer than 25 divergent pairs (answer 3).
3. **Correction: "arm A's live weight is never below the probe" is wrong for the code.** A positive Kelly Target always wins, even below 0.01. Divergent means a Kelly Target > 0 that differs from probe × regime, in either direction. The design is unchanged.
4. **With fewer than 30 model trades since `KELLY_SAMPLE_START_DATE`**, a positive Kelly Target is a vol-target ramp, not the bootstrap lower bound. Arm A is still the logged live weight, as registered, and the path is disclosed (answer 5).
5. **Returns:** both legs use the real qty, r_i comes from arm A's leg, and a B mismatch is counted.
6. **Pauses:** on a probe-weight change against the activation value, on a probe of 0, and on the decision log being off. The floor flag and the ATR multiple are recorded but never paused on.
7. **The guard's total weight** is over all 100 cohort entries' recorded weights, which are outcome-free. The usable-pair totals are reported too.
8. **The read point** is checked on the first daily report run. Marks follow the S3/S4 rule.
9. **The bootstrap seed** is 20261127.
10. **`kelly_better`** is only a sub-label of KEEP, from the mirrored bound.
11. **The cohort** counts entries with legs. Skipped entries go in the coverage line.

These S4 operator answers carry over by analogy: the live multiple on both legs each cycle, UNDERPOWERED freezing even when agreement is unavailable, and the readings recorded as one dated note with the design unchanged.

**Separately, out of scope here:** the `settings.py` description of `PAPER_PIPELINE_SKIP_REGIME_GATES` says the probe is neither withheld nor scaled by the regime multiplier. The code does both, so that docstring is stale and should get its own small fix.

## Operator answers (2026-11-28)
1. **Arm B's weight:** the probe as live applies it (base × min(regime, 1), withheld on DM / meta-label / vol), so w_A = w_B on probe entries.
2. **Pause basis:** the probe weight in force at activation (`controls_in_force`), not a pinned 0.01.
3. **Early UNDERPOWERED:** yes, freeze once the complete 100-entry cohort has fewer than 25 divergent pairs. Decided from weights alone.
4. **Adoption key:** build `PAPER_PIPELINE_FLAT_PROBE_SIZING` (bool, default False, paper only, in `ALLOWED_KEYS`) in PR 2, with the audit and `--rollback`.
5. **Sizing-path disclosure:** yes, exploratory only, through a nullable log-only column. If it touches the column-schema parity tests, drop it and disclose `sizing_source` counts instead (recommended answer; the operator didn't object).
