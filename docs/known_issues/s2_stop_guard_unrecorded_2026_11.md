# S2 shadow ledger did not record stops blocked by the bad-price guard (2026-11)

**Status: Fixed (2026-11-25), disclosure only (backlog F3 / execution sweep P7).** No exit, arm, metric,
planned n or read point changed. Branch `rule-study-adoption-and-stop-guard`.

## What happened

`execution/paper_entry_rules.py::evaluate_atr_stop` skips the ATR stop when price / entry is outside
`[STOP_MIN_PRICE_RATIO, STOP_MAX_PRICE_RATIO]` = `[0.5, 2.0]`, reason `implausible_price_ratio`. The
guard exists because such a ratio is more often an unadjusted split or a bad quote than a real move.
So a long that is down more than 50% is never stopped; it is held until a signal exit.

The S2 shadow ledger (`execution/rule_shadow.py`) uses the same function, which is right: arm A must
replicate the live rule. But the skip left no trace. The leg simply stayed open, so a reader of the S2
read could not tell how many pairs the guard had touched, or whether they leaned toward one arm. That
is a silent gap in an honest comparison: the arms that "would have fired" are judged on the held
outcome with no disclosure.

## Fix

- `rule_shadow_legs` gains three nullable columns (idempotent `ALTER TABLE ADD COLUMN` migration, now
  typed: `_ADDED_COLUMNS`): `guard_blocked_cycles` (INTEGER), `guard_min_price_ratio` (REAL),
  `guard_first_blocked_at` (TIMESTAMP). `RuleShadowStore.mark_guard_blocked` bumps the count, keeps the
  lowest ratio and the first time, on open legs only, and refuses a non-finite or non-positive ratio.
- `rule_shadow.guard_blocked_stop(leg, row)` returns the ratio only when the low side of the guard
  blocked a stop that the arm's multiple would otherwise have fired (same ATR choice as the live rule).
  It returns None when the stop could not have fired anyway (no ATR, price above the stop level, a
  signal exit, or the high side of the guard). The runner calls it for a leg whose skip reason is
  `implausible_price_ratio`, records the block under the usual `may_persist` gate, and counts it in the
  cycle summary (`guard_blocked`). A failed disclosure write is logged and never stops the cycle's
  exits. **The leg stays open**: the guard's trading behaviour is unchanged.
- The S2 report (`execution/rule_study_read.py::guard_blocked_counts`) adds `guard_blocked_per_arm`:
  per arm `legs`, `cohort` and (B, C) `cohort_pairs`. The CLI prints it and the Pilot progress block
  passes it through.

## How the study counts them

Neither as a stop hit nor dropped: a guard-blocked leg stays in its pair with its real later outcome
(signal exit, or marked to market at its last price), which is what the live rule does with the
position. The pre-registered d is therefore unchanged and the count is a disclosure next to the
verdict. Counting them as stop hits would measure a rule with no guard, which is not the registered
question, so no operator item was needed. Detail: `docs/experiments/s2_atr_stop.md`, "Guard-blocked
stops".

## Not changed

`validation/paper_rules_replay.py` (the V3X replay) applies the same guard in its own loop and does not
record blocked stops. It is a backtest, not the S2 evidence source, so it is out of scope here. The
webapp's Rule Tests screen does not show the new key yet (it is in the API response).

## Tests

`tests/test_rule_shadow.py` (helper cases, a gap-down recorded on all arms with the leg left open, no
record on an ordinary cycle, a failed record never stops the cycle, `may_persist` false records
nothing, the skip-reason constant pinned), `tests/test_rule_shadow_store.py` (old-table migration,
count / min ratio / first time, closed legs untouched), `tests/test_rule_study_report.py` and
`tests/test_pilots_rule_studies.py` (the disclosure, old legs without the columns, d and the verdict
unchanged, an old frozen read still formats).
