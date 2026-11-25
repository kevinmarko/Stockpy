# Paper-trade feedback loop fixes — implementation plan (2026-11-23)

Source: the second-round `/code-review high` (maths + paper-feedback focus,
`eaa8692..97298bc3`) and the independent advisor audit of how paper trades feed
back into sizing, scoring, weights, forecasting and training. Operator decisions
(2026-11-23): Kelly **option (b)**, fix **every** finding, raise the scoring
Edge Ratio minimum. Freeze status: bug fixes / measurement — allowed.

## 0. One evidence rule (foundation)
`execution/model_trade_policy.py`: `MODEL_TRADE_STRATEGIES` allowlist (default
`["main_pipeline"]`), `EXCLUDED_TRADES` (moved from
`scripts/feature_freeze_status.py`), option contracts excluded,
`filter_model_trades(df, strategy_col, since, ledger)`. Every learner uses it.

## 1. Kelly — option (b)
- `sizing/kelly.py::aggregate_kelly_lower_bound`: sample = model trades entered on
  or after `KELLY_SAMPLE_START_DATE` (2026-11-17 scoring cut-over), last 100;
  `n < 30` → NaN; else the **bootstrap 5th-percentile** Kelly (not the point
  estimate). Scale-in counts all model trades (history depth).
- Both copies use it: `strategy_engine.py` (paper) and `engine/advisory.py`
  (advisory / live Robinhood queue).
- Paper floor: `main_orchestrator.py` probe keeps sizing zero-Kelly BUYs at
  `PAPER_PIPELINE_PROBE_WEIGHT` after the cold start
  (`PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY`, default on). **No floor on the live
  queue** (real money: a measured zero stays zero).
- Breakeven (`ret == 0`) is no longer a loss sample for `b`.

## 2. Ledger integrity
- Bridge: allowlist via the policy (deny list kept as an extra guard).
- MCP `execute_paper_trade`: defaults to "Manual Trade", refuses model ids.

## 3. Scoring Edge Ratio (edge_garch ±15, paper + live queue)
Model trades only; skip truncated holds (entry before the bars), same-session
daily holds, and scale-mismatched entries (outside the entry day's range ±
`EDGE_RATIO_SCALE_TOLERANCE`); `EDGE_RATIO_SCORING_MIN_TRADES` 3 → 10; shrink
toward 1.0 by `n/(n+k)`, `k = EDGE_RATIO_SCORING_PRIOR_TRADES` (10).

## 4. Dynamic weights
`MODULE_DEFINITION_CUTOVERS = {"edge_garch": "2026-11-23"}`: the live IC window
never blends two definitions of a module's score.

## 5. Measurement
ML `paper_*` features strategy-filtered and unit-free; portfolio forecast skill
weights scale-free (relative MSE); post-mortem cost-basis labels; forward-test
sleeves sized at the live quote.

## Documentation
CLAUDE.md/AGENTS.md (Kelly ledger rule, probe wording);
`docs/architecture/{signal-engines,data-layer,execution,ml-and-reports,observability-and-apis,simulation-eval-reporting,validation-and-signals}.md`;
`docs/signals/edge_garch.md`; `docs/FEATURE_TIER_HISTORY.md`; regenerated
`docs/settings_liveness.json` and `docs/settings_field_census.*`.

## Verification
Targeted tests per package, then `make local-ci` (table in the PR), then an
independent review of the combined diff.
