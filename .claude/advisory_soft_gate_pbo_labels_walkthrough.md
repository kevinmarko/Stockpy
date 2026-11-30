# Advisory soft-gate demotion (audit f0684) and single-trial PBO labels — walkthrough

Branch `advisory-soft-gate-demotes-and-pbo-labels` (from `origin/main` 646abbe9). Two commits; not
pushed, no PR.

## Change 1 — macro soft gate demotes a BUY (commit 1)

**Re-verified first.** `engine/advisory.py` Step 8b soft gate (VIX > 30 / Sahm >= 0.5 /
`data_unavailable`) only did `adjusted_score -= penalty`; Step 9 mapped `raw_signal` (rewritten
only by the hard gate and the sector veto) to the base action. A BUY at score 60 with VIX 35 and
the size_down penalty of 10 (adjusted 50) stayed a sized BUY. The finding was correct.

**Fix** (`engine/advisory.py`, end of the soft-gate branch): for a STRONG BUY / BUY,
`adjusted_score < CONFIG["sell_score_threshold"]` (35) -> `raw_signal = "RISK REDUCE"`, else
`< CONFIG["buy_score_threshold"]` (55) -> `"HOLD"`. The bands match StrategyEngine's Phase-5
mapping (`>= 55` BUY, `35..55` HOLD, `< 35` RISK REDUCE). Nothing else is touched, so a HOLD or
RISK REDUCE is never promoted and a BUY still at or above 55 is unchanged. `macro_gate_reason`
gains "BUY demoted to HOLD (penalised score 50 < 55).", which is driver 0 of the rationale, and
the action phrase follows the action ("Maintain existing exposure without adding capital."). The
CONFIG comment now documents the re-map.

**Consumers.** `execution/queue_builder.py` builds intents only for BUY/SELL: HOLD is dropped, a
SELL of an unheld symbol is dropped, a held SELL with `suggested_exit_pct` 0.5 is the ordinary
half exit. `Advisory_Action` is otherwise read only for trade-context records. The paper
main_pipeline trades from StrategyEngine's own signal.

**Tests** (`tests/test_advisory_pause_gate.py::TestSoftGateDemotesAction`, 14 cases; the harness
`_patched_evaluate` gained `action_signal`/`score`/`position` kwargs). 4 failed on the old code
(`'BUY' == 'HOLD'` x2, `'BUY' == 'SELL'` x2); all 14 pass after the fix.

**Defaults changed:** none. **Real-money effect:** stricter only (fewer BUYs under macro stress).

## Change 2 — single-trial PBO labeled (commit 2)

The gate is unchanged: a one-trial adapter still records PBO 0.0 and passes `PBO < 0.50`.
`validation/pbo_basis.py` (stdlib leaf) derives `"single_trial"` / `"cpcv"` / `None` from
`n_trials`, which summaries, history rows and `validation_runs` rows already carry.

| Surface | Change |
|---|---|
| Summary JSON / history JSONL / DB blob | `to_summary_dict()["pbo_basis"]` |
| `ValidationHistoryStore._row_to_dict` | derives `pbo_basis` for older rows |
| HTML + CPCV reports | "— (single trial)" plus an explanation |
| `refresh_validations.py` | table prints `1-trial` + footnote; `--json` adds `pbo_basis` |
| `pilots/performance.py` | headline and metrics `pbo_basis` |
| `pilots/strategy_health.py` | row and trend-point `pbo_basis` |
| `pilots/strategy_report_card.py` | `predicted.pbo_basis` |
| `pilots/validation_trend.py` | snapshot row and trend point `pbo_basis` |
| `signals/dynamic_weights.py` + `pilots/dynamic_weights.py` | gate record `pbo_basis` (display only) |
| `shared/live_weight_deployability.py` + preflight | row `pbo_basis`; text "unmeasured (single trial)" |
| MCP Pilot tools | "unmeasured (single trial)" |
| Webapp | `PboBasis`, `fmtPbo`; Strategy Health (neutral chip, left off the PBO sparkline), Validation trend (table, left off the PBO chart), Report Card, honesty row (Pilot detail), Compare (never wins the best-PBO tint), Strategy Matrix dynamic weights |

Mock fixtures carry both cases: macd-trend headline + new Strategy Health row, `macd_trend`
validation-trend row, `new-strategy` report-card row, and `dividend_quality` dynamic-weights gate
are single-trial; every measured row is `"cpcv"`; rows with no backtest are `null`.

Not covered: the ML model registry (Models screen, MCP model tool, ForecastBackfill) has no trial
count, so its PBO basis is unknown and is shown as before.

## Verification

- Targeted pytest over every test file importing a changed module (217 files,
  `-n 4 -m "not network"`): 7037 passed, 3 failed. Two were exact-dict pins in
  `tests/test_pilots_api.py` that needed the new `pbo_basis` key (updated; the file now passes
  390/390 with `tests/test_module_global_cache_isolation.py`). The third,
  `test_module_global_cache_isolation.py::test_1_...`, did not reproduce in 3 reruns or in the
  `--dist loadgroup` offline suite. That file depends on `xdist_group` ordering, which the plain
  `-n 4` run does not honor.
- Webapp: `npm run --prefix webapp typecheck` clean; affected vitest files 217/217; new
  `SingleTrialPboLabel.test.tsx` + `format.test.ts` 38/38.
- Mock-mode Playwright (chromium, onboarding skipped): `/strategies/health`,
  `/strategies/report-card`, `/settings/strategy`, `/pilots/macd-trend`, `/compare` all render
  "— (single trial)" with zero console errors. `/marketplace` shows no PBO, so there is nothing to
  label there; it also had zero console errors.
- `scripts/local_ci.py --profile pr`: see the table below.

`scripts/local_ci.py --profile pr`, 2026-11-30. Run on HEAD 7d6f20cf plus the change-2 working tree,
which is the content of commit 2 apart from this walkthrough:

```
lint              PASS         0.7s
webapp-typecheck  PASS        29.4s
webapp-test       PASS       224.3s   (195 files, 2679 tests)
webapp-build      PASS        22.9s
bandit            PASS        15.1s
ml-audit          SKIPPED      0.0s  no watched path changed vs origin/main
ml-lookahead      SKIPPED      0.0s  no watched path changed vs origin/main
pip-audit         PASS         6.3s
offline           PASS      1148.6s   (23720 passed, 32 skipped)
coverage          PASS         7.7s
slow              PASS       246.6s   (62 passed, 1 skipped)
== all selected steps passed
```
