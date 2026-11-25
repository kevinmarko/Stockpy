# Pre-trade risk gate passed on NaN inputs (2026-11-25)

**Status:** Fixed (2026-11-25, operator-approved plan). Found by the execution/ bug sweep (#1401, operator items O1/O2).

## Symptom

`execution/risk_gate.py::PreTradeRiskGate` let a risk-increasing BUY through when one of its inputs was NaN:

- `max_position_size_check`: a NaN account equity, price or order quantity passed. `equity <= 0` and `price <= 0` are
  both False for NaN, so the guards fell through, and `notional > max_notional` is False with a NaN on either side.
  A probe with a NaN equity passed a 1e9-share BUY.
- `portfolio_heat_check`: a NaN `unrealized_pl` fails `< 0`, so the position silently dropped out of the heat sum
  (heat under-counted); a NaN equity made heat NaN, which passed `heat > limit`.
- `hmm_regime_check`: a NaN `hmm_risk_on_probability` reported `risk-off=nan <= threshold` as a measured pass.

No production source of NaN was found; this is defence in depth (CONSTRAINT #6: safety gates fail closed on missing data).

## Fix

- New helper `_is_finite_number()`.
- For risk-increasing orders, `max_position_size` fails closed on a non-finite equity, price, quantity, computed notional
  or limit; `portfolio_heat` fails closed on a non-finite equity or limit, or any open position with a non-finite
  `unrealized_pl` (the symbols are named in the reason).
- A missing (`None`) account or price keeps the existing skip policy; SELLs and other risk-reducing orders are unchanged.
- `hmm_regime_check`: a NaN probability takes the `None` path (pass) with the reason "HMM probability unmeasured (nan)"
  -- operator decision, 2026-11-25: no new blocking. In the live `size_down` mode this check never blocks anyway, and
  `engine/advisory.py` already sizes an unmeasured regime at 0 (#1371).

Finite inputs give identical verdicts. Pinned by `tests/test_risk_gate_nonfinite_inputs.py` (24 of its 32 cases failed
on the old code; the other 8 pin the unchanged finite / SELL / no-data behaviour).

## Where it applies

The paper order path (`OrderManager`) runs every check. The Robinhood queue (`execution/queue_builder.py`) defers both
account-level checks (`ACCOUNT_LEVEL_CHECKS`) to the Agentic preflight and builds its context through `_f()`, which
coerces NaN to 0 first; there the only change is the HMM check's reason text.
