# Walkthrough — leftover honesty fixes: DPH units, fabricated fundamentals defaults, capture-hook dry-run exclusion, FRED as-of (2026-11-18)

Follow-up to #1179, #1181, #1182 and #1183. These items were listed as "found, not fixed":
- `.claude/review_followups_queue_snapshot_regime_freshness_2026_11_17_walkthrough.md`
- the scoring-parity plan, `.claude/scoring_parity_and_input_defaults_implementation_plan.md`

Every change is a bug fix or observability. Scores, decisions, sizing and orders are unchanged; the evidence is below.

## 1. Display-only fundamentals columns (processing_engine / dto_models)

| Column / field | Before | After |
|---|---|---|
| `DPH` (Dividend Payback Horizon) | handed `dividend_yield` (a fraction) as the annual dividend in **dollars** → 3 cents a year on a $100 share → every payer showed the 40-year cap | handed `price × dividend_yield` |
| `dividend_growth_rate` | fabricated **2%** without ≥ 2 complete years of dividend history | NaN |
| `Gordon Fair Value` | NaN growth → priced at an assumed 0% | NaN when growth is unmeasured |
| `market_cap` / `price` / `beta` | missing → $0 / $0 / 1.0. A $0 price made DPH report its 99-year "never pays back" sentinel; beta 1.0 hid "unknown" | NaN; an explicit 0.0 stays measured |
| `held_percent_institutions`, `institutional_change`, `debt_to_equity` | 0.0 | NaN (these have no reader) |
| `Institutional Velocity` short-interest proxy | missing short interest read as 0 shares; a missing share count read as **one share** (scaling the proxy by ~1e9) | NaN unless all three fields are reported |
| `P/E` | not reported → 0.0 | NaN (null in the DB) |
| universe/DUMMY stub DTOs (production_steps ×2, advisory_inputs) | all-zero fundamentals | `FundamentalDataDTO.unavailable(...)` |

**Why decisions are unchanged:**
- No signal, aggregator, sizing or execution code reads `DPH`, `Gordon Fair Value`, `Quality Score`, `P/E`, `Beta`, `Institutional Velocity` or `Div Yield`. They feed COLUMN_SCHEMA display only (checked by grep across `signals/`, `strategy_engine.py`, `engine/`, `pipeline/`, `sizing/`, `execution/`, `api/` and `pilots/`).
- `Market Cap` *is* read by `signals/multifactor.py`'s microcap filter, but as `market_cap.fillna(0.0) < threshold`, so NaN behaves exactly like the old 0.0.
- The stub DTOs are never scored:
  - `graham_value` and `dividend_quality` read `context.fundamentals` only in per-ticker `compute()`.
  - `evaluate_security` builds its own context.
  - The vectorized modules and every `pre_compute` read the frame, not the stub.
- The scoring-parity harness and the input-coverage decision-identity tests pass unchanged.

Tests: `tests/test_fundamentals_display_honesty.py` (15).

## 2. Capture hook skips while a dry run is live (execution/agentic_inputs.py)

This is defense in depth on top of the two-way cycle/dry-run exclusion from #1181:
- While a dry run's `active.json` is live, `capture_event` saves nothing and logs `capture skipped: dry run <id> is active ...` to `capture_errors.log`.
- An unreadable dry-run folder counts as live (fail closed).
- A skipped capture only makes `assemble` exit 2, and the agent then writes the file itself.

Tests added to `tests/test_agentic_inputs.py` (3): live blocks, ended does not, unknown fails closed.

## 3. FRED macro snapshot as-of (data_engine → MacroEconomicDTO → regime explainer)

- `DataEngine.last_macro_raw_as_of` holds the observation date of each FRED value (T10Y2Y, BAMLH0A0HYM2, UNRATE, VIXCLS). It uses the date of the value actually used, so a trailing NaN in VIX is skipped.
- It holds None for a fabricated placeholder, and the FMP fallback rows' dates when that path is used.
- `MockDataEngine` reports `{}`.
- `build_macro_dto` passes it to the new reporting-only `MacroEconomicDTO.macro_data_as_of`. The kill switch and the regime logic do not read it.
- `execution/regime_explainer.py` reports `macro_kill_switch.inputs_as_of` and a "FRED data as of" text line.

Tests: `tests/test_data_engine_macro_raw_as_of.py` (6) and `TestFredInputsAsOf` in `tests/test_regime_explainer.py` (2).

## Deliberately not changed
- **RSI/RSI_2 neutral 50.0 fill** in `StrategyEvalStep` stays.
  - A registered MetaLabeler fills NaN with 0.0 (= extremely oversold), so NaN is not decision-neutral. 50 is "no signal" for both RSI modules.
  - The reasoning is documented at `MISSING_NEUTRAL_INPUT`.
- **Quality Score base 50** is a display heuristic (base plus points), not a measurement.
- **DPH's internal "percent passed as dollars" auto-scale** (`annual_div > 0.5 × price`) stays. With correct dollar input it only fires for a yield above 50%.
- **`signal_replay_balanced_blend` re-validation** needs network access, so the operator runs it.

## Docs
- `docs/architecture/data-layer.md` (DTO fields)
- `docs/architecture/signal-engines.md` (processing_engine display columns)
- `docs/architecture/execution.md` (capture hook, regime explainer)
- `docs/architecture/testing.md` (new test files)

## Verification
See the PR description for the `make local-ci` table.
