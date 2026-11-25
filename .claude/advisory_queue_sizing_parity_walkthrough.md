# Walkthrough: live-queue BUY sizing parity (2026-11-25)

## Why

The Robinhood queue sizes a BUY from `Recommendation.suggested_position_pct`, which
`engine/advisory.py::evaluate` produces. That value never went through
`sizing/position_sizer.py::size_position()`, so real money skipped three factors the paper
pipeline applies:

- the HMM regime multiplier (applied only above risk-off 0.80)
- the meta-label composite (never applied)
- the cold-start ramp (the full vol-target weight in a true cold start)

The operator signed off on the fix on 2026-11-25.
(`docs/known_issues/advisory_invented_macro_defaults_2026_11.md` item 4.)

## What changed

| File | Change |
|------|--------|
| `engine/advisory.py` | **Cold-start fallback.** It now goes through `cold_start_vol_target_weight`: capped at `CONFIG["kelly_cap"]`, then ramped by n/30, with the same `ramp_n` rule as StrategyEngine. Advisory keeps its own constants. |
| | **Step 10.** It composes the weight through `size_position()` with `strategy_out`'s `Regime_Multiplier` and `Meta_Label_Composite`, and the 5% cap stays final. |
| | **Missing inputs.** An unmeasured multiplier sizes the BUY at 0 and the rationale says why. |
| | **Bear factor.** It is no longer multiplied in on top of the regime multiplier, which already contains the same formula. It now supplies only its note. |
| | **New `key_indicators`.** `advisory_size_pre_regime` and `advisory_sizing_unmeasured`. |
| | **Telemetry.** `cold_start_kelly_cap` is reported, not counted as `was_capped`. |
| `tests/test_advisory_queue_sizing_parity.py` | New file. Covers parity wiring, regime and meta factors, the bear floor applied once, fail-closed cases and the 5% ceiling. |
| `tests/test_advisory_sizing_guardrail.py`, `tests/test_advisory.py` | Cold-start expectations updated to the paper rule, and the config-drift test rebuilt on `cold_start_vol_target_weight`. |
| `tests/test_advisory_pause_gate.py`, `tests/test_advisory.py` | The faked `evaluate_security` now reports the two multipliers the real engine always returns. In the pause-gate helper that is `bear_sizing_multiplier(p)`. |
| `tests/test_bear_regime_size_down.py` | Expectations updated: normal ×0.9, bear ×0.25 (applied once), and block mode by raw probability. |
| `tests/fixtures/run_once_advisory_golden/*` | Regenerated. Every diff is 5% → 0.48%, which is 0.20 × 1/30 × regime 0.72, plus the two new keys. |
| Docs | The known-issue write-up with before/after tables, the index row, `docs/architecture/signal-engines.md`, and `CLAUDE.md`/`AGENTS.md` (position-sizing rule). |

## Deviation from the plan

`sizing_was_capped` / `sizing_binding_constraint` still come from the pre-regime step, not from
the `SizingDecision`. The composition step can't bind a ceiling, because both multipliers are at
most 1, and it is called without `raw_weight`. So the pre-regime telemetry is the accurate one.

## What it does live

- **Regime and meta-label.** The factors apply on every BUY: at HMM risk-on p the queue now sizes ×p, or the
  0.25 floor in `size_down` mode, × the meta-label composite.
- **Unmeasured HMM.** It now sizes 0 on the queue itself, not only through the agentic preflight veto.
- **Cold start.** The ramp matters only on a fresh ledger with fewer than 30 model trades, or after a
  `KELLY_SAMPLE_START_DATE` cut that leaves fewer than 10 fresh trades (2% instead of 5% at 3 fresh trades).
- **No setting is added and none changes.**
- **When it takes effect.** After merge and a daemon restart.

## Verification

- The targeted suites: advisory, guardrail, bear, queue, parity phase 1, strategy engine, shadow golden
  and the new parity file.
- `make ci` (result in the PR).
- **Non-vacuity check:** with the pre-change `engine/advisory.py`, 8 of the 10 new tests fail.
