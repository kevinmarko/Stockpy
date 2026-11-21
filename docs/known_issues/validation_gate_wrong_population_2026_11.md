# Validation gate judged the wrong population (2026-11)

**Status:** Fixed in code (2026-11-21, PR `validation-gate-trading-scope`). The preflight
change is live as soon as it merges; the order-time half ships behind
`RISK_GATE_VALIDATION_OWNER_ENABLED`, **default off** — turning it on is the operator's call.

## Symptom

On the operator's Mac, `python scripts/preflight_check.py` failed exactly one check,
`validation_reports`, every day, with a reason listing a dozen strategies at
`deployable=False`. Nothing could make it pass short of re-tuning research strategies until
they passed — which is the overfitting the gate exists to prevent.

## Root cause — two opposite failures

1. **The preflight judged too much.** `check_validation_reports` required every one of the ~30
   `scripts/refresh_validations.py::STRATEGY_REGISTRY` entries to be deployable and fresh. Most
   of those place no orders: research candidates that honestly FAIL
   (`docs/VALIDATION_STRATEGY_FIX_LOG.md`), control variants built to be compared against
   (`paper_rules_no_regime`, `paper_rules_naive_sma200_vix`), and per-variant rows whose own
   `deployable` the registry marks as not authoritative. A check that is always red is a
   check nobody reads.
2. **The order-time check judged nothing.** `execution/risk_gate.py::minimum_validation_check`
   reads `RiskContext.validation_reports`, but none of the four production `RiskContext(...)`
   sites (`main_orchestrator.py`, `execution/queue_builder.py`, `execution/flatten_proposal.py`,
   `broker_live_execution_mcp.py`) filled it, so every order passed "not in registry — pass
   conservatively". `main_pipeline`, the one strategy that places orders automatically, had
   never been judged against its validation, and `docs/HOW_TO_GUIDE.md` said the opposite.

A subtler point: `paper_rules_family`'s `deployable=True` means *some* variant survives the
multiple-testing correction. It does not mean the configuration that is live (V0, all rules
off — the one losing money, `paper_pipeline_losses_regime_flip_entries_2026_11.md`) passes.

## Fix

- **`execution/validation_owner.py`** (new, pure, never raises): `resolve_validation(strategy_id)`.
  For `main_pipeline` it matches the live settings to a pre-registered
  `validation/paper_rules_replay.VARIANTS` entry (regime raw/calibrated plus T/k/w, entry cap,
  sector cap, ATR stop and cooldown, run-up filter) and returns `deployable=True` only when the
  family report is deployable and ≤ 30 days old **and** that variant's own family-deflated DSR,
  Sharpe and MaxDD clear `validation/thresholds.py` (PBO is family-level, so it isn't re-used per
  variant). Missing / stale / corrupt / non-finite / unmatched → `False` with the exact reason.
  The earnings blackout and probe weight can't be replayed; when on they are disclosed after
  `| not replayed:`. Any other strategy id → `None` ("no validation owner").
- **Preflight:** `validation_reports` (blocking, name kept) judges only that verdict;
  `validation_reports_research` (new, warning-only) lists every other registered problem by name
  and names the unowned order sources. `--validation-staleness-only`: CRITICAL on the scoped
  check; WARNING with its own dedup key only for research *upkeep* problems (stale / missing /
  unreadable), never an honest FAIL.
- **Order time:** with `RISK_GATE_VALIDATION_OWNER_ENABLED` on, `main_orchestrator` resolves the
  verdict once per cycle and passes `{"main_pipeline": verdict is True}`; a non-pass withholds
  every `main_pipeline` BUY. `minimum_validation_check` now passes every SELL, so exits, ATR stops
  and RISK REDUCE always run. Flag off = no data, exactly the old behavior (golden test).

## Not changed (disclosed)

- The Robinhood `advisory`/`composed` queue, `flatten_on_kill` and MCP agent orders have **no**
  validation owner — no backtest covers the weighted-sum ensemble. Blocking them on "no owner"
  would stop the real-money path, so they are named on the research line instead of passed.
- No strategy was re-tuned. Honest FAILs stay FAILs.

## What turning the flag on would do today

If V0 fails on its own (the operator's 9-variant run decides this), every `main_pipeline` BUY is
withheld, the paper ledger stops adding trades and the feature-freeze count (26/30) stalls until
the config moves to a passing variant or the result changes. That trade-off is why it ships off.

## Tests

`tests/test_validation_owner.py` (resolver), `tests/test_preflight.py`
(`TestValidationReportsTradingScope`, `TestValidationReportsFireAlert`,
`TestValidationStalenessOnlyFlag`), `tests/test_risk_gate.py` (SELL exemption),
`tests/test_pipeline_validation_owner_wiring.py` (flag off/on golden order lists). Each was
confirmed to fail against the pre-fix source.
