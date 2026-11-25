# Risk gate missing-price asymmetry: investigation + pin (2026-11-25)

Operator asked to "fix" the gap reported after B7: `PreTradeRiskGate.max_position_size_check` passes a BUY with a
missing price but fails it closed on NaN. Per CLAUDE.md (real-money gating = plan first) I investigated before any code.

## Finding
Audit of all 8 production `RiskContext` builders: only the Robinhood queue sends risk-increasing BUYs with a missing
price, by design (unheld BUYs are notional-sized and capped, priced live downstream, Robinhood-reviewed, human-confirmed).
Every other builder either records NaN or refuses to open without a finite price. A gate change (missing → fail closed)
would block every new Robinhood-queue BUY and close no real hole.

## Operator decision (AskUserQuestion)
Pin it with a guard test; no behaviour change.

## Changes
- `tests/test_risk_gate_missing_price_invariant.py`: gate asymmetry pins; queue unpriced-BUY-is-notional-capped pin;
  AST allowlist of reviewed `RiskContext` builders (+ stale-entry check).
- `execution/risk_gate.py`: docstring note only.
- Docs: `docs/known_issues/risk_gate_missing_price_asymmetry_2026_11.md` + README row; `docs/architecture/execution.md`
  sentence; `docs/architecture/testing.md`.

## Not done (would need its own plan)
Fail-closed on a missing price, made safe by having the queue builder pass the cycle's decision price for unheld BUYs.
