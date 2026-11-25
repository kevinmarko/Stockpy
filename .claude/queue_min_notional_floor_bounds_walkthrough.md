# Walkthrough: bound the BUY round-up floor (O1 on PR #1390) — 2026-11-25

Plan: `.claude/queue_min_notional_floor_bounds_implementation_plan.md` (operator-approved 2026-11-25).
Write-up: `docs/known_issues/queue_min_notional_floor_unbounded_2026_11.md`.

## What changed
- `execution/queue_builder.py`
  - `_single_name_cap_pct()`: lazy read of `engine.advisory.CONFIG["max_single_position_pct"]`; `None` when
    unreadable / non-finite / <= 0. Called only while the floor is on and a BUY is below it.
  - `_floor_binding_limit(snapshot, floor=, max_notional=)`: returns `None` when
    `floor <= min(cap if > 0, pct × total_equity, buying_power)`, else the name of the tightest limit.
    Unknown/non-finite buying power → `"buying_power_unknown"`; bad pct → `"max_single_position_pct_unknown"`.
  - `_intent_dict(..., min_notional_dropped=None)`: a below-floor BUY whose floor is not affordable is
    dropped (INFO log + an entry `{symbol, sized_notional, floor, binding}` appended to the list).
  - `build_execution_queue`: payload carries `min_notional_dropped` next to `min_notional_per_order`, only
    while the floor is on.
- `settings.py` description/comment, `settings_keysets.py` DANGEROUS reason, `shared/env_io.py` comment.
- Regenerated `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json` with their scripts
  (line-number shifts only).
- Docs: `docs/architecture/execution.md`, `docs/GO_LIVE_CHECKLIST.md`, `docs/RUNBOOK.md`,
  `docs/HOW_TO_GUIDE.md`, the known-issue write-up and its `docs/known_issues/README.md` row.

## Behaviour
| Case (floor on) | Before | After |
|---|---|---|
| $1,500 account, pct 1e-9, floor $100, no cap | $100 BUY (6.7% of equity) | dropped, `binding: max_single_position_pct` |
| $40 BUY, buying power $80 | $100 BUY | dropped, `binding: buying_power` |
| $40 BUY, buying power unknown / NaN / inf | $100 BUY | dropped, `binding: buying_power_unknown` |
| $40 BUY, floor $100, cap $50 | $50 BUY | dropped, `binding: max_notional_per_order` |
| $40 BUY, $10k equity, $3k BP, cap $500 | $100 BUY | $100 BUY (unchanged) |
| BUY at/above floor | capped as usual | unchanged |
| floor 0 (default, live) | — | byte-identical; bounds never read |

## Verification
- Regression tests on the unfixed builder: 16 failed, 20 passed. After the fix: 36 passed.
- Targeted set + `local_ci.py --profile quick`: results in the PR body.

## Real-money effect
None while the floor is 0 (the live value).
