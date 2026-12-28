# Plan: name a stand-in forecast as one

## Context

The daily discovery scans of 2026-12-24, 12-25 and 12-28 read "the 30-day blended forecast implies 0.0%
upside" for every name. That is the F3 naive gate working as designed (default on since 2026-11-21): no
model is admitted yet, so the published `Forecast_30` is today's price and `Forecast_30_Is_Fallback` is
True. `signals/forecast_alignment.py` already scores it 0, so no action or score leans on it. The gate and
its 60-outcome threshold stay as they are (operator decision 2026-12-20,
`docs/known_issues/forecast_review_2026_12_fixes.md`).

The defect is the wording: a stand-in reads as a 0% prediction.

## Change (wording only)

1. `engine/advisory.py`: read `Forecast_30_Gated_Naive` from the fresh fit; `_build_rationale` says "no
   30-day forecast" with the reason when `forecast_is_fallback is True`. False and unknown (None) keep the
   old sentence. A reused pipeline forecast does not carry the reason, so its text names both causes.
2. `investyo_mcp_server.py`: `get_recommendation` and `trigger_forecasting` show "none (stand-in $X, not a
   prediction; scored as neutral)".

Not changed: `Recommendation.forecast`, `forecast_30d_pct`, `key_indicators` keys, scores, actions, sizing,
the queue, and the JSON block's fields.

## Tests

`tests/test_rationale_verbosity.py`, `tests/test_advisory.py`, `tests/test_investyo_mcp_server.py`, then
`make local-ci ARGS="--profile quick"`.

## Docs

`docs/known_issues/forecast_review_2026_12_fixes.md` (live-symptom section). No rule or command changed, so
`CLAUDE.md` / `AGENTS.md` stay as they are.
