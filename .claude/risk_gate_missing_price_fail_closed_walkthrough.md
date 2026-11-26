# Risk gate missing-price asymmetry: walkthrough (2026-11-25)

Plan: `.claude/risk_gate_missing_price_fail_closed_implementation_plan.md`. Write-up:
`docs/known_issues/risk_gate_missing_price_asymmetry_2026_11.md`.

## Outcome: investigated, then pinned. No behaviour change.
The operator asked to fix "missing price passes the position-size check, NaN fails it". I audited all 8 production
`RiskContext` builders before writing any code. Only the Robinhood queue sends risk-increasing BUYs unpriced, and it
does so by design: those intents are notional-sized and capped, priced live downstream, reviewed by Robinhood and
confirmed by the operator. A gate change would have blocked every new queue BUY. The operator chose to pin the
asymmetry instead.

Note: the branch name (`risk-gate-missing-price-fail-closed`) predates that decision. Nothing fails closed that
didn't before.

## What was added
- `tests/test_risk_gate_missing_price_invariant.py`, 7 cases:
  - the gate's 4 behaviours (missing passes, NaN fails a BUY, finite is measured, exits skip);
  - the queue pin: an unheld BUY has no gate price **and** is `qty=None` with a capped `target_notional`;
  - an AST allowlist of the 8 reviewed builders, plus a stale-entry check.
- `execution/risk_gate.py`: a docstring note on `max_position_size_check`. Comment only.
- Docs: the known-issue write-up, a README row, a sentence in `docs/architecture/execution.md`, and
  `docs/architecture/testing.md`.

## Evidence that the guards work (mutation checks, both reverted)
- A throwaway production file building `RiskContext(current_prices={...} if price == price else {})` failed
  `test_no_unreviewed_builder` by name.
- Removing the per-order notional cap from `queue_builder.py` failed the queue pin: `assert 500.0 <= 300.0`.

## Verification
- Targeted: 551 passed (risk gate, queue builder, live MCP, all sleeves, flatten proposal, regime explainer,
  artifact naming).
- After rebasing onto origin/main (1 new commit): the guard and naming tests, 10 passed.
- Quick gate on a clean worktree at HEAD f958f28:

| step | result | time |
|---|---|---|
| lint | PASS | 0.2s |
| webapp-typecheck | PASS | 21.0s |
| webapp-test | PASS | 141.9s |
| webapp-build | PASS | 23.3s |
| bandit | PASS | 16.6s |
| ml-audit | SKIPPED (no watched path changed) | 0.0s |
| ml-lookahead | SKIPPED (no watched path changed) | 0.0s |

## Defaults / real-money effect
None. No setting, default or gate decision changed. The only runtime-file edit is a docstring.
