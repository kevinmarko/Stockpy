# A/B/C rule testing — task tracker

Plan: `.claude/abc_rule_testing_implementation_plan.md` (approved 2026-11-23).

## Phase 0 — land the open PRs
- [x] #1325 bear size-down merged (2026-11-23)
- [x] #1322 skip regime vetoes merged
- [x] #1323 module sleeves merged
- [x] #1320 outcome attribution merged
- [x] #1319 outcomes panel merged (main at d035229ad, which also has #1327 and #1329)
- [x] Operator decision: #1325 size-down governs. The owning session built it into #1322:
      `_probe_weight_for_row` scales by `min(Regime_Multiplier, 1.0)`
- [x] Re-plan checkpoint with Fable (see "Changes from the approved plan" in the plan)

## PR-A — entry-decision log (Phase 1 + S1 study doc)
- [x] `data/entry_decision_store.py` + conftest isolation fixture (B1, Sonnet)
- [x] Hooks in `_execute_broker_orders`: per-rule verdict columns, entry-rule skips, probe
      withheld, kelly_nonpositive, unsizable, sleeve-short cash, budget at submission,
      risk gate / broker reject, kill switch, submit error, taken; `finally` flush;
      `may_persist` from BrokerExecutionStep; dry runs log nothing (lead)
- [x] Fill job over stored adjusted bars, horizons in bar rows (B2, Sonnet)
- [x] Report with two-way clustered SEs + S1 gate; snapshot replay (B2)
- [x] `docs/experiments/README.md` + `s1_runup_cap.md` (B3, Sonnet)
- [x] Hook tests `tests/test_entry_decision_orchestrator_hooks.py` (test-writer, Sonnet)
- [x] Settings census / liveness regenerated; architecture, testing, history docs
- [x] Fable pre-PR review (2026-11-23): no order-path issues; 5 high/medium measurement findings
- [x] Lead fixes for the review: raw `kelly_target` + `effective_weight` + `regime_multiplier`,
  verdicts for every BUY candidate (`not_evaluated` default), `rule_caps` on submission cap skips,
  `kelly_unmeasured`, `order_error` rows, `kill_switch` rows for unreached candidates, no flush on
  cancel, `probe_unknown`; 8 new hook tests (21 pass)
- [x] S1 dated amendment (survivorship gate, SPY-session horizons, thinning + two-way CR1 SEs,
  collapse priority, replay is a pre-read only); README template updated
- [ ] Builder (Opus) fixes to fill/stats/report/replay for H1–H3, M1, M4, M5; lead re-verifies
- [ ] `make local-ci` green, PR opened and merged, main checkout synced
- [ ] Follow-up: run `scripts/fill_entry_decision_outcomes.py` daily (manual for now)

## PR-B — rule arms + S2 (Phases 2–3), re-planned per Fable
- [ ] S2 first as a zero-capital shadow evaluation of `evaluate_atr_stops` at 2.0 / 2.5 / 3.5
- [ ] Arm runner modeled on `execution/module_sleeves.run_module_sleeves`; arm A is a sleeve
      replica `rulearm/<study>/a`, not live main_pipeline; no refactor of live code
- [ ] `execution/rule_arm_ids.py`; extend `is_paper_sleeve_strategy`; `family_of` branch
- [ ] `OrderIntent.experiment_arm` threaded to `apply_fill`
- [ ] `docs/experiments/s2_atr_stop.md` pre-registered before the arm starts
- [ ] Isolation tests, docs, `make local-ci`

## PR-C — HMM credit proxy replay (Phase 4): SUPERSEDED, not built (2026-11-24)
Other PRs closed the history gap by a more direct route than the planned splice:
- #1326 made `BAA10Y` the live HMM's credit input (`HMM_CREDIT_SPREAD_SERIES`, default), so the
  replay and the live HMM read the same series and no HY-OAS-scale splice or agreement check is needed.
- #1330 (fit ensemble) and #1337 re-ran `paper_rules_family` over 2005-06..2026-11 with the live
  ensemble: PIT readings on 5,388/5,508 rows, deployable=True, PBO 0.400
  (`docs/VALIDATION_STRATEGY_FIX_LOG.md`, "paper_rules_family on the HMM fit ensemble").
- Still open (operator's call, recorded there): the live paper-rules config matches no
  pre-registered variant, and probe sizing is not replayed, so main_pipeline stays unvalidated.
