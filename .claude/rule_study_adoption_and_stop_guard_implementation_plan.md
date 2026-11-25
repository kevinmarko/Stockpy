# Rule-study adoption fail-closed (F2) and S2 stop-guard recording (F3): implementation plan

Branch `rule-study-adoption-and-stop-guard`. Brief approved by the operator through the coordinating
session (improvement wave 2026-11-25); backlog items F2 and F3 in
`.claude/improvement_backlog_2026_11.md` (execution sweep P8 and P7).

## Off-limits
Anything real-money; a study's pre-registered arms, metrics or planned n; the stop guard's own trading
behaviour (`execution/paper_entry_rules.py::evaluate_atr_stop` is not edited).

## F2: "could not decide" blocks auto-adoption
- `execution/rule_study_promotion.py::_sleeve_state` gains a fourth state, `undecided`, returned when
  the frozen sleeve read's entry for the arm has `sleeve_contradicts` that is neither True nor False and
  the arm is not a registry-confirmed sizing-only arm. Previously this returned `ok` ("sleeve: not
  checked — ...") and adoption went ahead.
- `_decide_inner`: `undecided` -> `_Decision("refuse", "sleeve_undecided: <detail>", status=refused,
  alert=True)`. It goes through `_record_open`, so the reason lands in the `rule_study_promotions` row
  and alerts once per distinct reason. A frozen sleeve read never changes, so the refusal stands until
  the read expires (`PROMOTION_MAX_READ_AGE_SESSIONS`) or the operator decides by hand. Logged at WARNING.
- The sizing-only exemption is cross-checked against the registry
  (`execution.rule_arm_sleeves.sizing_only_arms`): a sleeve file that says "not_run_sizing_only" for an
  arm that does run a sleeve is `undecided` too (fail closed). An unreadable registry check -> undecided.
- The interrupted-apply recovery path is unchanged (its write already happened; it only finishes the
  audit), except that an undecided sleeve no longer contributes a "not checked" note.
- Paper behaviour changed: auto-adoption no longer proceeds when the sleeve state can't be determined.

## F3: guard-blocked ATR stops are recorded in the shadow ledger
- `data/rule_shadow_store.py`: three nullable columns on `rule_shadow_legs` (idempotent ALTER migration,
  generalised from the REAL-only list): `guard_blocked_cycles` (INTEGER), `guard_min_price_ratio` (REAL),
  `guard_first_blocked_at` (DATETIME). New `mark_guard_blocked(leg_id, price_ratio, at)` (open legs only).
- `execution/rule_shadow.py`: new pure `guard_blocked_stop(leg, row)` -> the price ratio when the stop
  was skipped by `STOP_MIN_PRICE_RATIO` AND the arm's stop level would have been crossed without the
  guard (ATR available), else None. In the exit loop, a leg with `implausible_price_ratio` calls it and
  records the block. The leg stays open, exactly as the live rule holds the position (no new exit).
  `summary["guard_blocked"]` counts them per cycle.
- `execution/rule_study_read.py` (exit report): `guard_blocked_per_arm` = per arm, legs with at least
  one guard-blocked cycle, plus the cohort-pair count where the arm or control was blocked. Disclosure
  only: d, the bootstrap, the tail check and the verdict are unchanged. `scripts/rule_study_report.py`
  prints it; `pilots/rule_studies.py` passes it through in the exit progress block.
- Does counting change the registered metric? No: a guard-blocked leg stays in its pair with its real
  later outcome (signal exit or mark-to-market), as the live rule would; it is neither a stop hit nor
  dropped. Documented in `docs/experiments/s2_atr_stop.md`.

## Tests (each fails before, passes after)
- `tests/test_rule_study_promotion.py`: undecided sleeve refuses and records the reason; a fake
  sizing-only claim refuses; existing "not checked -> applied" expectations updated.
- `tests/test_rule_shadow.py`: guard-blocked leg recorded with ratio, stays open; not recorded when the
  ATR is missing; `guard_blocked_stop` unit cases.
- `tests/test_rule_shadow_store.py`: migration adds the columns; `mark_guard_blocked` keeps the min ratio.
- `tests/test_rule_study_report.py` / `tests/test_pilots_rule_studies.py`: `guard_blocked_per_arm`.

## Documentation
- `docs/known_issues/rule_study_adoption_sleeve_undecided_2026_11.md`,
  `docs/known_issues/s2_stop_guard_unrecorded_2026_11.md`, README rows.
- `docs/experiments/s2_atr_stop.md`: "Guard-blocked stops" section.
- CLAUDE.md: no rule changes.
