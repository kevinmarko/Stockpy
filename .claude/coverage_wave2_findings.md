# Coverage wave 2 — findings (cloud-credit buildout, 2026-11-25)

## Baseline (measured once, this worktree, HEAD 2ff661929)

Command: `.venv/bin/python -m pytest -m "not network and not slow" -n 3 -q -p no:cacheprovider --cov=pilots --cov=execution --cov=pipeline --cov=signals --cov=sizing --cov=regime --cov=validation --cov=forecasting_engine --cov=processing_engine --cov=macro_engine --cov=strategy_engine --cov=data_engine`

Result: 19,871 passed, 9 failed, 16 skipped in 433 s. **TOTAL over the measured packages: 36,184 statements, 3,147 missed, 91% (branch coverage on).**

The 9 failures were pre-existing and unrelated to this work (not investigated here):
- `tests/test_gemini_live_chat.py` (4, auth/gating)
- `tests/test_measure_settings_census.py` and `tests/test_settings_liveness.py` (3, stale committed generated artifacts)
- `tests/test_rag_index.py` (2, real-FAISS subprocess eviction)

## Highest-risk tier, ranked by missed statements (execution, sizing, pipeline, validation; >= 25 missed)

| Module | Stmts | Missed | Cover |
|---|---|---|---|
| `pipeline/production_steps.py` | 2296 | 280 | 87% |
| `execution/rule_arm_sleeves.py` | 1221 | 155 | 86% |
| `execution/rule_study_read.py` | 1607 | 98 | 93% |
| `execution/rule_study_promotion.py` | 777 | 94 | 88% |
| `execution/agentic_cycle.py` | 1159 | 82 | 93% |
| `execution/module_sleeves.py` | 502 | 63 | 87% |
| `pipeline/advisory_inputs.py` | 521 | 56 | 89% |
| `validation/harness.py` | 534 | 53 | 88% |
| `execution/agentic_preflight.py` | 1235 | 50 | 95% |
| `execution/queue_builder.py` | 411 | 43 | 88% |
| `execution/agentic_order_guard.py` | 383 | 43 | 87% |
| `execution/forward_test_sleeves.py` | 500 | 42 | 91% |
| `execution/kill_switch.py` | 105 | 40 | 57% |
| `execution/fmp_paper_broker.py` | 370 | 39 | 89% |
| `execution/trade_context.py` | 207 | 37 | 84% |
| `validation/pit_hmm_regime.py` | 339 | 36 | 89% |
| `execution/agentic_research.py` | 403 | 35 | 91% |
| `sizing/kelly.py` | 288 | 34 | 87% |
| `execution/gate_digest.py` | 374 | 32 | 88% |
| `execution/agentic_dryrun.py` | 387 | 31 | 90% |
| `execution/regime_explainer.py` | 341 | 29 | 91% |
| `execution/agentic_inputs.py` | 422 | 29 | 92% |
| `validation/paper_rules_replay.py` | 537 | 27 | 93% |
| `execution/rule_shadow.py` | 497 | 27 | 93% |
| `execution/extended_quotes.py` | 498 | 26 | 94% |
| `execution/agentic_review.py` | 732 | 25 | 96% |

## Picks (missed statements weighted by risk)

1. `pipeline/production_steps.py` — 280 missed, the most in the codebase; every daemon cycle runs it.
2. `execution/rule_arm_sleeves.py` — 155 missed; paper sleeves sharing the paper account.
3. `execution/kill_switch.py` — only 40 missed but 57%, the lowest of any safety gate; tests only, no behaviour change.

Skipped on purpose: `agentic_*` / `queue_builder.py` (real-money path; tests would be fine, but the hard limit puts any bug they find out of reach, and the kill switch is the higher-value safety gap).


## Outcome (2026-11-25, finished by the coordinating session)

The headless run was stopped mid-task to free Mac RAM and left WIP snapshots. The coordinating session
finished it, without changing any test's intent:
- removed the committed `coverage_wave2_baseline.txt` (a scratch file that should never have been committed);
- re-measured each pick (numbers in `docs/test_coverage_analysis.md`):
  - `pipeline/production_steps.py`: 48% → 88% over its owning test files;
  - `execution/rule_arm_sleeves.py`: 83% → 90%;
  - `execution/kill_switch.py`: 54% → 98%;
- ran the new files twice: 327 passed both times;
- fixed the one real bug the tests found (`_utc(pd.NaT)`, see
  `docs/known_issues/rule_arm_sleeves_nat_decision_time_2026_11.md`) and turned its two strict xfails into
  normal tests.
