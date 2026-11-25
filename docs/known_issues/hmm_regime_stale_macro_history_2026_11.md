# HMM regime read a stopped macro history as today's regime (2026-11)

**Status: Fixed (2026-11-25), operator-approved ("Fix the stale HMM one").**
Branch `hmm-regime-stale-macro-unavailable`. Source: engines bug sweep row O1
(`.claude/bug_sweep_engines_2026_11_findings.md`).

## What was wrong

`MacroEngine.compute_hmm_risk_on_probability` (`macro_engine.py`) fits the HMM
on `regime/hmm_regime.py::build_feature_matrix`, which joins SPY returns/vol
with the FRED VIXCLS and T10Y2Y histories (plus the optional credit spread and
T10YIE) and drops every row that is missing a feature. When the macro history
stops (a FRED outage, a `HistoricalStore` whose top-up stopped), the frame's
"latest" row is just the last date that has every feature, however old. The
HMM then returned a `risk_on_probability` for that old date as if it were
today's, with no age check and, on the raw path, no as-of date at all.

Reproduced (sweep probe, `HISTORICAL_STORE_ENABLED=False`, calibration off):
SPY through 2026-11-25 and macro through 2026-09-02 (84 days stale) returned
`risk_on_probability=0.788`, `regime_state_label="bull"`. The snapshot path
(`data_engine.fetch_macro_raw`) already rejects the same series when their
newest observation is more than `data_engine.FRED_MAX_OBSERVATION_AGE_DAYS`
(10 days for VIXCLS/T10Y2Y/BAMLH0A0HYM2) old; the HMM path had no bound.

The calibrated path (`HMM_REGIME_CALIBRATION_ENABLED`) reported the old date as
`calibrated_as_of` but did not gate on it.

## Fix

`macro_engine.hmm_macro_history_staleness(features, series_ids, now_utc)`
measures the calendar-day age of the last feature row against today's ET
session date (`shared.market_hours.et_session_date`) and compares it with the
largest `FRED_MAX_OBSERVATION_AGE_DAYS` entry among the macro series the fit
actually used (series without an entry, T10YIE and BAA10Y, add no bound). The
rule is the snapshot path's own (`age > bound`, `fred_observation_is_stale`), so
no new threshold. An undatable or empty frame counts as stale (fail closed).

`compute_hmm_risk_on_probability` checks it on `fit_features` (after the
calibrated path's partial-session drop, so the frame the fit, the raw read-out
and every ensemble member end on) and, when stale, returns the existing
unavailable shape: `None`, via `_calibration_unavailable("macro_history_stale")`.
The warning log names the as-of date, the age, the bound, today's ET session
and the last SPY/VIXCLS/T10Y2Y dates; with calibration on, the sidecar
`hmm_regime_calibration.json` records `status="unavailable"`,
`reason="macro_history_stale"` and a `detail` block with the same numbers.

Weekends and holidays: data current through Friday is 3 days old on Monday
morning, 4 with FRED's one-session VIX lag, 5 on the Monday after Thanksgiving
with macro through the Wednesday; the bound is 10. Fresh data is bit-identical
to before (checked against `origin/main`'s code on the same inputs, and by the
tests below).

A stale SPY frame would also trip the bound (the last row is the last date with
every feature). That is also not a current reading, so failing closed is
right; the log shows which input stopped.

## What an unavailable HMM does downstream (unchanged code, traced 2026-11-25)

- `execution/risk_gate.py::hmm_regime_check`: a None probability SKIPS (passes)
  the check, by operator decision (#1414). Unchanged.
- `signals/regime_multiplier.py`: None gives a NaN multiplier ("unmeasured").
  `sizing/position_sizer.py::size_position` then sizes a NEW entry at 0.0 and
  names the input in `unmeasured_inputs`. StrategyEngine's `Kelly_Target` and,
  since #1371, `engine/advisory.py::evaluate`'s `suggested_position_pct` both go
  through it, so **Robinhood-queue BUYs size to $0** (`advisory_sizing_unmeasured=1`,
  "Not sized: ... unmeasured this cycle"). Exits, holds and RISK REDUCE do not
  read the multiplier.
- `execution/agentic_preflight.py::regime_level_reasons`: a None probability
  also vetoes every Robinhood BUY with `regime_unavailable`.
- Paper pipeline: `Kelly_Target` is 0 (above), and the probe
  (`main_orchestrator._probe_weight_for_row`) is withheld with
  `regime_multiplier_not_positive` on a NaN multiplier, so main_pipeline opens
  **no new paper positions** while the HMM is unavailable, whatever
  `PAPER_PIPELINE_SKIP_REGIME_GATES` says (that flag only removes the risk
  gate's vetoes, and the `hmm_regime` check already skips on None). Paper exits
  are unaffected. No NaN reaches a size and nothing raises.
- `MacroEconomicDTO`: the HMM-based "RISK ON -> NEUTRAL" downgrade and the
  faster RECESSION kill-switch agreement need a probability, so they do not
  apply; the rules-based regime and base kill switch are unchanged.
- The forward-test, module and rule-arm sleeves do not read the regime
  multiplier or the HMM probability (grep), and skip `hmm_regime`, so they are
  unaffected.

## Tests

`tests/test_macro_engine_hmm_stale_macro.py`: macro truncated N days before the
SPY end (11/14/30/84 stale; 0/1/2/6/8 current, bit-identical to the unbounded
run), the exact 10/11-day boundary, Monday morning (with and without the VIX
lag), the Monday after Thanksgiving, the calibrated path (sidecar detail,
partial-drop pushing the frame past the bound, fresh reading unchanged), the
helper (bound selection, ET-not-UTC date, undatable/empty frames) and the
downstream chain above. Before the fix 12 of the first 21 fail; after, all 25
pass.
