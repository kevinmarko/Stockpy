# Plan: bound the real-money BUY round-up floor (review finding O1 on PR #1390)

**Approval:** the operator approved this change on 2026-11-25 ("add the floor check"), relayed by the
coordinating session of the 2026-11-25 improvement wave. The brief below is that approved plan, so
this session wrote it down instead of entering plan mode (nobody was watching to approve one).
Finding: `.claude/review_2026_11_25_merged_prs_findings.md` → O1.

## Problem
`execution/queue_builder.py::_intent_dict` rounds any positive sized BUY up to
`ROBINHOOD_MIN_NOTIONAL_PER_ORDER`, then applies the per-order cap. A probe with pct 1e-9 came out at
$100. On a small account that can exceed the advisory's 5% single-name cap
(`engine/advisory.py` `CONFIG["max_single_position_pct"]`) or the buying power, and it undoes #1371's
deliberate regime × meta-label shrink. The floor is off (0) today, so there is no live effect.

## Change (scope: this rule only, no other real-money change)
A BUY sized below the floor is rounded up **only when** `floor <= min(limits)`, where the limits are:
- the per-order cap, when the cap > 0;
- `max_single_position_pct × total_equity` (the same equity the BUY is sized from);
- the snapshot's `buying_power`.
Fail closed: unknown / non-finite buying power, or an unreadable advisory single-name pct, makes the
floor **not affordable**. Otherwise the BUY is **dropped** (no intent) and:
- logged at INFO with symbol, sized notional, floor and binding limit;
- recorded in a new payload list `min_notional_dropped` = `[{symbol, sized_notional, floor, binding}]`
  (the builder has no existing skipped/dropped convention), present only while the floor is on.
A BUY already at or above the floor is unaffected; the cap still applies last. With the floor at 0
the queue stays byte-identical (pinned by the extended test). `min_notional_applied` now always means
"final notional == floor" (the review's cosmetic note is resolved by construction).

Behaviour that changes when the floor is on: a below-floor BUY with floor > cap is now dropped
instead of being capped (previously floor 100 / cap 50 gave a $50 order).

## Tests (`tests/test_queue_min_notional.py`)
New: tiny BUY on a small account → dropped; floor above buying power → dropped; floor within all
limits → rounded up as before; floor 0 → identical (extended: no `min_notional_dropped` key);
unknown/non-finite buying power → dropped; unreadable single-name pct → dropped. Updated: the
"cap 50 beats floor 100" case — the below-floor BUY is now dropped. Run before the fix (fail) and
after (pass).

## Docs
`docs/architecture/execution.md`, `docs/GO_LIVE_CHECKLIST.md`, `docs/RUNBOOK.md`,
`docs/HOW_TO_GUIDE.md`, the setting's `description` in `settings.py` (+ regenerate the settings
census/liveness artifacts with their scripts), `settings_keysets.py` DANGEROUS reason text,
`docs/known_issues/queue_min_notional_floor_unbounded_2026_11.md` + its README row.

## Verification
`tests/test_queue_min_notional.py`, `tests/test_queue_builder.py`, the queue golden tests,
`tests/test_agentic_preflight*.py`, then `.venv/bin/python scripts/local_ci.py --profile quick`.
