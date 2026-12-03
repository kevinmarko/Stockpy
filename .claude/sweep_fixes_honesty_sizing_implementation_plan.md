# Implementation plan: sweep group B (honesty, sizing, data correctness)

Branch `sweep-fixes-honesty-sizing`. Source: 19 automated code-review findings (sw003, sw074-077,
sw080-081, sw086, sw198-199, sw205-206, sw215-217, sw219, sw226, sw255, sw268), confirmed by a second
pass. Each is re-verified against the code before it is fixed; a wrong finding is skipped with the reason
in the walkthrough.

## Approach per finding

1. **sw075** -- `size_position` keeps `was_capped` as the pre-escalation state; escalation stays visible as
   `binding_constraint="escalation"`. Multi-cycle test through a real in-memory `CapAuditStore`.
2. **sw255** -- `get_history_incremental`: a `None` delta returns the cache without persisting.
3. **sw205** -- `pilots/scoring.py` default paths become call-time functions of `settings.OUTPUT_DIR`.
4. **sw268** -- cleanup script bounds the stored-date read to `report_date >= since` and never flags a
   pre-since date. RUNBOOK warning + repair steps for a pre-fix `--apply`.
5. **sw198** -- `train_meta_labelers._build_price_panel`: a live run drops (never synthesizes) a failed or
   short symbol.
6. **sw199** -- CPCV call declares `return_horizon_days=21`, `freq=252/21`, conservative
   `sampling_step_days=1` (signatures read from `validation/metrics.py`).
7. **sw003** -- `compile_dashboard` Price = first positive finite or NaN; fix the NaN-truthy forecasting
   guards that read it.
8. **sw076** -- per-strategy payoff: losses but no wins gives `b=0`.
9. **sw077** -- triple barrier omits incomplete events (deadline past the last bar, no touch).
10. **sw074** -- bridge deletes its pickle on a failed registry update; bootstrap requires
    `artifact_file` == loaded pickle (fail closed).
11. **sw217** -- `get_positions` nulls price/value/P&L for an estimated mark, adds `unpriced`; webapp
    types + mock parity; typecheck; lab panel renders "—".
12. **sw219** -- `get_checked_quote` with the marking staleness rule; Quick Trade rejects stale quotes.
13. **sw080** -- `trigger_forecasting` passes `persist_forecast=False`.
14. **sw081** -- `update_universe_tickers` seeds from settings, syncs the runtime-flags override, honest
    message.
15. **sw086** -- Fama-French: honest unavailable on fetch failure, monthly regression, no global reseed.
16. **sw215/sw216** -- narrative `bridge_reached` from the excursion record; None stays None.
17. **sw206** -- drop the WATCHLIST refusal; fix the drop warning.
18. **sw226** -- Gravity step 29 patches `settings.ALERT_NTFY_TOPIC` and stubs `urlopen`; fix the source
    check.

## Verification

- A regression test per fix that fails on the pre-fix file (revert-check by restoring the `origin/main`
  copy of the changed file and re-running the test).
- Targeted `tests/test_<module>.py` for every touched module, the offline suite, and
  `make local-ci ARGS="--profile quick"`.

## Documentation

- `docs/known_issues/sweep_honesty_sizing_fixes_2026_11.md` + README row.
- Architecture: `signal-engines.md` (sw075, sw076, sw003, sw086), `ml-and-reports.md` (sw074, sw077,
  sw198, sw199), `data-layer.md` (sw255), `observability-and-apis.md` (sw217, sw219, sw080, sw081),
  `webapp-and-gui.md` (sw217), `simulation-eval-reporting.md` (sw215, sw216).
- `docs/RUNBOOK.md` §3.38 (re-run order and the cleanup-script warning).
- No CLAUDE.md/AGENTS.md change: no rule, command or top-level fact changes.
