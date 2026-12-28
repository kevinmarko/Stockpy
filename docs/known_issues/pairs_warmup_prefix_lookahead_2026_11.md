# Pairs z-score saw later bars inside the half-life warmup prefix (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `signals/` bug sweep
(`.claude/bug_sweep_signals_2026_11_findings.md`, finding F2). Severity 3 (MEDIUM; lookahead in a
backtest signal). `signals/pairs_trading.py` is not a registered `SignalModule`, so no live or paper score
moved. No setting changed.

## Symptom

`generate_pairs_signals` sets its rolling z-score window from a half-life fitted on the first
`half_life_lookback` (63) bars of the spread, then emits z-scores (and positions) from bar
`zscore_window // 2` on. A z-score at bar 40 was therefore computed with a window length fitted on bars
0..62, i.e. on data after bar 40. The 2026 fix that moved the half-life from the full series to this prefix
documented causality only "for t >= warmup"; the perturbation tests (`tests/test_pairs_lookahead.py`) put
their cutoff at 63 and 250, so the prefix itself was never checked.

Probe (300-bar cointegrated pair, a drifting random walk added to `y` after bar 40): **36 of the 40 z-scores
before bar 40 changed.** The helper's extreme ×5 + 1000 rescale did not show it, because both runs clamped to
the same half-life.

Reached by the pairs validation adapter (`scripts/refresh_validations.py`) and the on-demand pairs MCP tools
(`pairs_ondemand.py`).

## Fix

`z_score.iloc[: warmup - 1] = NaN`. The last warmup bar (index `warmup - 1`) and everything after it are
unchanged: their window uses only bars at or before them. The NaN z-score keeps the state machine flat
(position 0) on the masked bars.

Before/after on the probe pair: finite z-scores before bar 62, 43 → 0; positions before bar 62, 0 → 0;
z-scores and positions from bar 62 on bit-identical; total return unchanged (0.0211). A series where the
old code opened a position inside the first 62 bars loses that trade.

## Test

`tests/test_pairs_lookahead.py::test_pairs_no_lookahead_inside_the_warmup_prefix` fails before the fix and
passes after.

## Later change (2026-12-28)

The pairs rebuild (`docs/VALIDATION_STRATEGY_FIX_LOG.md`, same date) replaced the fixed 63-bar prefix. The half-life is
now refitted at every bar on the spread up to that bar, and nothing is reported before bar 500, so `half_life_lookback` is
gone. The rule stands: no bar uses a window length estimated from later bars.
