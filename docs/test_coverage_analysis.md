# Test-Coverage Analysis

## Executive summary

**2026-08-05 re-audit — top-line result: coverage has genuinely improved, not regressed, since the
last pass, and this round's highest-value find was a real, previously-unknown production bug caught
and fixed along the way (see "Phase 6" below).** The codebase's source surface grew from 234 to
**343 Python modules** (excl. `tests/`, `gui/`, `webapp/`) since 2026-07-14, and the test suite grew
faster still — **413 `test_*.py` files, ~8,400 `def test_` functions** locally, confirmed against the
real GitHub Actions CI run for the current `main` HEAD (commit `45ad294`, run
[30997767741](https://github.com/kevinmarko/Stockpy/actions/runs/30997767741)): **9,188 passed, 0
failed, 25 skipped, real measured coverage 68.42%** — up from the 61% baseline this doc's `.coveragerc`
floor (`fail_under = 58`) was set a few points below. The floor has real headroom to raise now (see
Phase 6). This re-audit's methodology and its one major correction to the *process* (not just the
numbers) are covered in Phase 6; the prior audits' findings below (Phases 1-5) remain accurate and are
left as historical record.

The Stockpy test suite is large and genuinely mature — **4,547 test functions across 266 `test_*.py`
files** as of the 2026-07-14 re-audit (up from 3,446 tests / 203 files at the original audit) — with
disciplined conventions: fully-offline mocking, in-memory DB isolation, dedicated no-lookahead
perturbation proofs, and dead-letter resilience checks. The structural gaps from the original audit
(no coverage measurement, no CI) are resolved (see "Current state" below), and the five highest
risk×gap engine modules flagged in Phase 3 (`simulation_engine.py`, `main_orchestrator.py`,
`evaluation_engine.py`, `strategy_engine.py`, `research_engine.py`) now have owning suites.

**This re-audit's core finding:** the codebase has grown ~30% in both source surface and test surface
since the original audit, but growth has been uneven. New *engine* modules are consistently tested
(pilots/, `desktop/orchestrator_daemon.py`, `api/pilots_api.py`, `allocators/dual_momentum.py`,
`data/edgar_fundamentals.py`, `watch_engine.py` all landed with owning suites). Two categories
initially looked like real, unexercised gaps: (1) **`Gravity AI Review Suite.py`**, the codebase's
biggest single file at ~14,900 lines and its own-documented deployability gate, has **zero
`def test_` functions of its own**; and (2) a **GUI "render-wrapper" pattern** has emerged where
`gui/<feature>.py` holds tested pure logic but the actual Streamlit tab entry point at
`gui/panels/<feature>.py` also contains real, non-trivial pure helper functions with no direct test
coverage. A full two-round investigation of (1) — 38 of ~50 step blocks read and cross-checked against
the live test suite by direct execution, not assumption — **substantially revised the initial
framing**: nearly every Gravity step turns out to be independently, often more rigorously, covered by
dedicated test files already; only 4 genuine gaps surfaced across the whole investigation, 3 of which
are now mirrored. The file having zero tests of its own never meant its checked behaviors were
untested — the real gap was verified traceability, not missing coverage. See the Phase 5 section for
the full, evidence-based breakdown.

**Phase 5 implementation status: complete for this pass.** Closed: the `gravity_audit.py` pure-helper
tests; the `alerting_mcp`/`mcp_remote_adapter` owning suites; `data/robinhood_client.py` (0%→94%);
`ai_verification_prompts.py` (91%, plus a correction to what its `GravityAIAuditor` class actually
does vs. what its docstring claims); the full two-round Gravity step investigation with 3 of 4
confirmed gaps mirrored; and `investyo_mcp_server.py` (0%→84%, 99 tests) — which also surfaced and
fixed two real, previously-shipped-broken tools (`configure_alerts`/`send_test_alert` importing a
module that doesn't exist, and two plot tools writing to a hardcoded personal-machine path from the
retired Antigravity IDE). Two stray dead root test files were deleted and one unrelated pre-existing
test that silently made a live network call was fixed. The full offline suite (5,179 tests) is green
after every change. `webapp/` component tests and the CI coverage-floor ratchet are also done (the
latter: `fail_under = 58` in `.coveragerc`, a few points below the measured 61% whole-suite baseline).
The only item not closed or substantially addressed this pass is the long tail of ~18 GUI
render-wrapper panels' pure helpers beyond `gravity_audit.py` — see the Phase 5 section for exact
status per item.

---

## Current state

### The numbers

| Metric | Original audit | 2026-07-14 re-audit | 2026-08-05 re-audit |
|--------|-----------------|----------------------|----------------------|
| `test_*.py` files under `tests/` | 203 | 266 | **413** |
| `def test_` functions | 3,446 | 4,547 | **~8,400** |
| Source `.py` files under version control (excl. tests, `gui/`, `webapp/`) | ~180 (estimated) | 234 | **343** |
| pytest collection scope | `testpaths = tests` (pytest.ini) | unchanged | unchanged |
| Coverage measurement | none → added in this audit's Phase 1 | `pytest-cov` + `.coveragerc` in place | unchanged |
| **Real measured coverage (offline suite, real CI run)** | n/a | 61% | **68.42%** — [run 30997767741](https://github.com/kevinmarko/Stockpy/actions/runs/30997767741), commit `45ad294` |
| CI automation | none → added independently in parallel | `.github/workflows/ci.yml` runs `-m "not network"` + `--cov` on every push/PR | unchanged; now split into `test`/`test-slow` jobs (PR #606) |
| `pytest.ini` `markers` section | absent (unregistered `@pytest.mark.slow` warning) | present — `network` and `slow` are both registered | unchanged |
| `.coveragerc` `fail_under` floor | n/a | 58 (a few points below the 61% baseline) | **58 — now 10+ points below the real 68.42% baseline; has room to raise (see Phase 6)** |

**Methodology note for the 2026-08-05 figures:** this round deliberately used the *real* GitHub Actions
CI job log for the current `main` HEAD as ground truth for coverage and pass/fail counts, rather than a
local re-run — see Phase 6 for why. `test_*.py` file/function counts are from a local static count
(`find`/`grep`), which is environment-independent and unaffected by that distinction.

The "2026-07-14 re-audit" column above is the audit baseline captured before Phase 5 implementation
work began that same day. After Phase 5 (6 new test files, several existing files extended, 2 dead
files deleted): **272 `test_*.py` files, 4,748 `def test_` functions**, full offline suite (`-m "not
network"`) green.

### What is genuinely strong

This is not a thin suite — several areas are covered to a high standard and should be preserved as
the template for new tests:

- **No-lookahead / no-leakage proofs.** A shared `tests/lookahead_check.py` utility plus dedicated
  `*_lookahead.py` / `*_no_leakage.py` files perturb future data and assert indicator/forecast
  outputs are byte-identical up to the cutoff (RSI, MACD, ATR, Aroon, Chandelier, the (since archived) CNN-LSTM
  scaler, triple-barrier labels, HMM `predict_proba`). This is the codebase's single most valuable
  test category and it is thorough.
- **Fully-offline determinism.** Network I/O is uniformly monkeypatched (`unittest.mock` +
  `monkeypatch`); no test hits Yahoo/FRED/Robinhood except explicitly-gated live smoke tests
  that skip when credentials are absent (the Alpaca smoke test moved to `legacy/tests/` on 2026-09-30).
- **DB isolation.** `tests/_db_isolation.py` and the `TransactionsStore(db_url="sqlite:///:memory:")`
  pattern keep DB-dependent tests hermetic and free of on-disk state bleed.
- **Risk-gate and resilience depth.** All ten `PreTradeRiskGate` checks, the kill switch,
  reconciliation drift, order idempotency, and dead-letter degradation paths each have focused tests
  (`test_risk_gate.py`, `test_kill_switch.py`, `test_reconciliation.py`,
  `test_order_manager_idempotency.py`, `test_dead_letter_resilience.py`).
- **No-fabricated-metrics discipline.** `test_no_fabricated_metrics.py` and per-module NaN-vs-0.0
  assertions enforce CONSTRAINT #4 across engines.
- **Per-file "Coverage:" docstrings.** Most test files document exactly which behaviors they pin,
  which makes gap analysis tractable.

---

## Structural gaps

### (a) No coverage measurement (resolved by this change)

At audit time there was no `pytest-cov`, no `coverage.py`, no `.coveragerc`, and no `[coverage]`
section in any config file — the suite's real reach was unknown, dead code and untested branches
were invisible, and there was no floor to ratchet against. This change adds `pytest-cov` +
`.coveragerc` (branch coverage, sensible omits) so `pytest --cov` yields real numbers, used in the
module-level table below.

### (b) No CI (resolved independently, extended by this change)

At audit time `.github/` contained only `CODEOWNERS` and `pull_request_template.md` — there was no
`.github/workflows/` directory, so nothing ran the suite on push or PR. An independent,
concurrently-developed change added `.github/workflows/ci.yml` (offline suite via
`-m "not network"`, Python 3.12) before this change merged. Rather than add a second, duplicate
workflow, this change extends that existing workflow with `--cov`/coverage-summary steps.

### (c) Hygiene issues

- **Stray, never-collected root test files — resolved in Phase 5.** `test_gravity.py` and
  `test_mock_abc.py` lived at the repo root, not under `tests/`; because `pytest.ini` pins
  `testpaths = tests`, they were never collected or run in CI. Investigating them (rather than just
  moving them, per the original plan) found both were dead weight, not gaps: `test_gravity.py`'s
  entire assertion — an unknown-strategy `run_validations()` call returns `deployable=False` with an
  `"error"` key — is already a real, passing pytest test at
  `tests/test_refresh_validations.py::TestRunValidations::test_unknown_strategy_is_dead_lettered`.
  `test_mock_abc.py` was a scratch script proving out a `sys.modules`-injection technique for mocking
  `tensorflow` that was never adopted — the actual test suite (`tests/test_forecasting_engine.py`)
  uses a simpler `monkeypatch`-based `_no_tensorflow` fixture instead, so the script's own technique
  is unused elsewhere in the codebase. Neither file contained a real `assert` (both were print-based
  scratch scripts) so even a mechanical rehome would not have added a genuine pytest test. **Both were
  deleted** rather than rehomed, per this codebase's own "delete rather than carry dead code" convention.
- **Unregistered marker — resolved.** `pytest.ini` now has a `markers` section registering `network`
  and `slow`; `--strict-markers` is set, so a typo'd marker fails loudly instead of silently no-op'ing.
  No action needed.
- **New in Phase 5: an unmarked live-network test found while verifying the suite end-to-end.**
  Running the full offline suite (`pytest -m "not network"`) after the Phase 5 changes below surfaced
  one pre-existing failure unrelated to any of them: `tests/test_harness_buyhold.py` makes a real,
  unmocked `yf.download("SPY", ...)` call and had no `@pytest.mark.network` marker, so it was not
  being deselected by CI's `-m "not network"` filter and would fail (or silently pass/fail depending
  on network conditions) in any offline environment. Fixed by adding the marker — the offline suite is
  now genuinely network-free end to end (verified: 5,025 collected, 0 failures with `-m "not network"`).

---

## Module-level gaps

Ranked by risk × gap. Modules below have real `pytest --cov` percentages where a dedicated coverage
run was performed after a new owning suite landed. "No owning file" means no `tests/test_<module>.py`
exists and the module's logic is exercised only incidentally (or not at all) by other tests — verified
here not just by filename convention but by grepping `tests/*.py` for actual import statements of
each candidate module, to rule out both false negatives (imported under a different alias/pattern)
and false positives (a bare package-level import that doesn't actually exercise the module).

| Module | Lines | Current coverage | Risk if broken | Proposed tests |
|--------|-------|------------------|----------------|----------------|
| `simulation_engine.py` | 258 | **81%** via `test_simulation_engine.py` (Phase 3, confirmed still in place). | High — CLAUDE.md mandates every new strategy be *proven here* before wiring into `strategy_engine.py`. | Done. |
| `main_orchestrator.py` | 3,518 lines / 1,310 statements (2026-11-25) | **67%** via `test_main_orchestrator.py` alone (re-measured at 24% before the T3 tests); **98%** across every test file that imports it (was 89%). See Phase 7. | High — the async master pipeline. | Done (T3, 2026-11-25). The old "live-broker/reconciliation" residual no longer exists: Alpaca's removal (2026-09-30) took both out of this module. Left: the `__main__` re-exec and CLI blocks, the import-time TensorFlow guard, and three defensive `except` arms (Phase 7). |
| `evaluation_engine.py` | 2,189 (871 stmts) | **85%** via `test_evaluation_engine.py` (2026-11-25, cloud-credit buildout T2; was 43%, 482 → 121 missed statements, branch coverage on). New classes cover `scoring_edge_ratios` (every skip rule, shrinkage, lookback, symbol keys, intraday/tz bars, and a perturbation test proving bars after the last exit never move the value), `calculate_equity_curve_metrics` (independent Sharpe/MaxDD/duration/CAGR/Calmar math, NaN-not-zero degrade paths), `recommendation_tracking_report` / `_price_at_or_before` / `calibration_curve` edge branches, `_maybe_fetch_intraday_hold_period`, and `evaluate_portfolio`'s batched-provider, Brinson-Fachler, CoVaR and broker-fallback branches. **One real bug found and now fixed (#1372):** `_price_at_or_before` returned the OLDEST close at/before the target on a descending (or shuffled) index, skewing `recommendation_tracking_report`'s model entry/exit prices; pinned by `TestPriceAtOrBefore` (descending, shuffled, NaN cases). | High — feeds sizing and reporting. | Done. Residual 15%: `calculate_edge_ratio`'s intraday/degenerate branches, the QuantFAA import fallback, `_heat_limit_breached`'s unmeasured-symbol rules, `_calculate_brinson_fachler_compat` error paths, and the `__main__` demo block. |
| `strategy_engine.py` | 668 | **76%** via `test_strategy_engine.py` (Phase 3, confirmed still in place). | High — core signal-generation + tactical-range + sizing surface. | Done. |
| `research_engine.py` | 498 | **89%** via `test_research_engine.py` (2026-11-25: was 54%; added behavior tests for `compute_correlation_clusters`, `fetch_returns_for_clustering` and the `__main__` self-check). | Medium — analytics feeding risk/attribution. | Done; remaining misses are defensive guards in the metric methods (L117-395). |
| `diagnostics_and_visuals.py` | 1,115 | **Partial**, unchanged since the original audit — HTML-report path covered (`test_html_report.py`, `test_diagnostics_extra.py`); broader Plotly/chart-generation helpers are not. | Medium — active report path. | Still open: figure objects build from fixtures, empty/degraded inputs render placeholders not crashes. |
| `data/robinhood_client.py` | — | **Removed 2026-11** (no production caller); its plain-text watchlist helpers moved to `data/portfolio_sync.py`, tested in `tests/test_portfolio_sync.py`. `tests/test_robinhood_client.py` was deleted with it. | — | — |
| **`Gravity AI Review Suite.py`** | **~16,062 lines / 6,962 statements (2026-08-05 measured)** | **Confirmed, hard-measured 0% via the real CI coverage report (`Gravity AI Review Suite.py 6962 6962 498 0 0%`, run 30997767741)** — no longer "effectively 0% by direct execution" as an estimate; this is now a directly-measured number from `pytest-cov`, and this substantially overstates the real *behavioral* gap** (fully investigated in Phase 5, two rounds). The file has **zero `def test_` functions of its own** and (space-containing filename) is architecturally excluded from ordinary pytest collection. Round 1 investigated all 20 `step_61`–`step_91` methods (the later Tier/Task-numbered audits): **every one already independently covered**, e.g. `step_78_advisory_agent_audit` ↔ `tests/test_advisory_agent.py`, `step_89_rolling_beta_lookahead_audit` ↔ `tests/test_indicators_lookahead.py`. Round 2 investigated the earlier, higher-a-priori-risk `step_1`–`step_58` inline-block layer (18 audits spanning CPCV/PBO/DSR deployability, the full Kelly/vol-target sizing stack, the HMM regime detector, the tail-scenario stress gate, all six bugs in the 2026-06 regression audit, and more) and found the SAME result: **near-total coverage already exists**, often more rigorously than Gravity's own checks (e.g. the BUG-6 Monte-Carlo-drift check in `tests/test_bug_fixes.py` is a genuine AST-based semantic-pattern detector, strictly stronger than Gravity's literal-string match). Across **both rounds combined (38 steps investigated), exactly 4 genuine gaps surfaced** — all now closed except one, deferred with reasoning (see Phase 5 item 1). | **Revised from Highest to Low-Medium.** The file's own test-count (0) never reflected the real risk — behavioral coverage exists for the checks that matter; what was missing was verified traceability, not tests. | Done, to the extent practical: 3 of 4 confirmed gaps mirrored (`settings.DRY_RUN` default in `tests/test_settings.py`, `TieredCostModel.estimate_round_trip_cost()` in `tests/test_cost_model.py`, `CANONICAL_REGIMES`-vs-`MacroEconomicDTO` cross-check in `tests/test_signal_weight_validation.py`). The 4th (a zero-`position_size`→$10,000 default guard in `pipeline/production_steps.py::StrategyEvalStep`) is real but deferred — see Phase 5 item 1 for why. Remaining low-value items: `step_82`–`step_86` (LLM/AI-panel audits, likely covered by the many `test_*_panel.py`/`test_gravity_ai_*.py` files given the pattern held everywhere else) and the confirmed-but-cosmetic duplicate step-numbering ("STEP 22"/"STEP 23" each label two unrelated audits) are not worth further investigation time given this evidence. |
| `ai_verification_prompts.py` (a prompt-compilation scaffold for an LLM-based "Gravity AI Auditor", distinct from `Gravity AI Review Suite.py`'s own `step_*` static-analysis audits above) | 337 | **Done in Phase 5 — 91%** via `tests/test_ai_verification_prompts.py` (15 tests), up from partial (only `tests/test_gravity_prompt_sourcing.py`'s registry-fallback coverage). **Correction to this doc's original characterization:** reading `GravityAIAuditor` in full for this work found the class does NOT do what its own docstring claims — "pre-checks the code via RegEx for required terminology" and "interacts directly with the Claude/OpenAI APIs" are both aspirational, not implemented. The class has exactly two real methods: `generate_prompt_for_step` (pure string concatenation) and `run_full_validation_suite` (matches step numbers against `ALL_PROMPTS` and appends a **hardcoded stub** `AIReviewReport(status="PENDING_API_CALL", score=0.0, ...)` — it never calls an LLM, never checks a `ValidationCriterion`, and never produces a real PASSED/FAILED verdict). The original roadmap plan ("mock the LLM call, assert each of the 6 ValidationCriterions is checked") described logic that does not exist in this file — there are 8 steps, not 6, and no criterion-checking code to test. | Medium — gates strategy deployment per CLAUDE.md's "Gate deployable status... in verification audits" convention, though the actual gating logic turned out to live elsewhere (this file is scaffolding, not the auditor itself). | Done: prompt compilation (system+step+code ordering/inclusion), the stub-report shape and its silent-skip-on-unknown-step-number behavior, `ALL_PROMPTS`'s 8-step/no-gaps/no-duplicates structure, and dataclass round-trips. Remaining 9% is the `if __name__ == "__main__":` demo block, not part of the public API. |
| `investyo_mcp_server.py` | 1,515 | **Done in Phase 5 — 84%** via `tests/test_investyo_mcp_server.py` (99 tests), up from 0%. Not the same server as the GitHub MCP integration; this is the repo's own MCP server exposing ~28 tools/3 resources/1 prompt to MCP clients (Claude Desktop, etc.) over SSH via `mcp_remote_adapter.py`. **Two genuine, previously-undetected bugs found and fixed while reading the file to write these tests:** (1) `configure_alerts`/`send_test_alert` imported from `alerting.notifier`, which doesn't exist (`alerting` is a plain module, `alerting.py`, not a package) — both tools raised `ModuleNotFoundError` on every single call, silently caught and returned as a generic "failed" string; fixed to import from `alerting_mcp.notifier` (the correct sibling module, itself covered by `tests/test_alerting_mcp_notifier.py`). (2) `plot_equity_curve`/`plot_portfolio_equity` wrote artifacts to a hardcoded personal-machine path (`/Users/kevinlee/.gemini/antigravity/brain/<uuid>`) left over from the retired Antigravity IDE — fixed to use `settings.OUTPUT_DIR / "artifacts"`, this codebase's established convention. | High for a 1,515-line, zero-covered surface — realized: the two bugs found are exactly the kind of regression this gap allowed to ship silently (both tools were completely non-functional in production with no test to catch it). | Done: all 3 resources, the prompt, `query_investyo_db`'s SELECT-only guard, `execute_paper_trade`, `update_watch_rules`/`update_universe_tickers` file I/O, `get_portfolio_summary`'s P&L math, PIT-audit tools, `get_model_registry_status`, `get_execution_queue`, `get_trade_journal`, `configure_alerts`/`send_test_alert` (also the regression proof for bug fix #1), both bug-fix regression tests, and representative + argv-level coverage of the ~10 near-identical subprocess-wrapping tools. Remaining 16% is mostly deep exception branches and the `if __name__ == "__main__":` CLI block. |
| `alerting_mcp/notifier.py` (197) + `mcp_remote_adapter.py` (26) | 223 | **Done in Phase 5** — `tests/test_alerting_mcp_notifier.py` (21 tests: each channel handler's success/skip/exception-swallowed path, the `send()` dispatcher's fan-out and per-channel exception isolation, the JSON config store's round-trip and corrupt-file degradation) and `tests/test_mcp_remote_adapter.py` (3 tests: the exact `gcloud compute ssh` command built, stdin/stdout/stderr passed through untouched, exit-code propagation). | Medium — `alerting_mcp` is an alert-dispatch surface (same failure-domain as `observability/alerts.py`). | Done. One real bug caught in review of the new tests themselves, not the source: an early draft of the dispatcher tests patched `notifier._send_email`/`_send_ntfy` module attributes, which `send()` does not consult (it dispatches through the `CHANNEL_HANDLERS` dict, bound to the original functions at module-load time) — the patches were silent no-ops, and one such test was making a real unmocked network call to ntfy.sh. Fixed by patching `notifier.CHANNEL_HANDLERS` entries directly via `monkeypatch.setitem`. |
| ~~GUI render-wrapper panels (`gui/panels/*.py`)~~ | — | **Stale row, corrected 2026-11-25 (coverage wave 2):** the whole Streamlit app, `gui/panels/` included, was deleted in 2026-09 (CLAUDE.md, "Frontend strategy"); git history has it. `tests/test_gravity_audit_panel_helpers.py` went with it. No longer a coverage gap. | — | — |
| `webapp/` (Pilots PWA — React/TypeScript, ~separate stack from the Python suite above) | n/a (JS/TS) | **2026-08-05 re-measured: 39/45 screens have tests, 36/55 components have tests — grown substantially but no longer "fully done" now that the app itself has grown (was 9 files/100 tests covering every then-existing screen; the screen/component count has since roughly doubled and 6 screens + 19 components shipped since without matching tests).** See Phase 6 for the specific untested files (`charts.tsx`, the `Settings*` sub-screens, `BottomNavigation.tsx`) and the mock/live API parity mechanism (compile-time `typeof liveApi` type annotation, not a runtime test). | Medium — real, shippable consumer-facing surface. | Partially open — see Phase 6 items. |
| ~~`gravity/__init__.py`~~ | — | **Deleted 2026-07-10** — this was a dead, unimported duplicate of `Gravity AI Review Suite.py`'s `GravityAIAuditor` class from an incomplete Phase 4b package extraction (see `docs/plans/IMPROVEMENT_PLAN.md`'s "4b Gravity split" row). Its 10 audit steps with no live-file equivalent were migrated into `Gravity AI Review Suite.py` (step_75–step_85) before deletion. No longer a coverage gap. | — | — |
| `engine/llm_commentary.py` / `engine/opal_research.py` | 194 / 107 | **0% (measured, run 30997767741) — new 2026-08-05 finding.** A matched pair of thin CLI preview wrappers (`python -m engine.opal_research SYMBOL`, `python -m engine.llm_commentary SYMBOL`); both docstrings state they reuse already-tested business logic and don't reimplement it, but neither has any test file, import, or subprocess invocation anywhere in `tests/`. | Medium — CLI-only preview tools for Tier-9 features; a regression in arg parsing or the preview-mode stub for `alerting.notify` could silently send a real ntfy push instead of a preview. | Open — see Phase 6. |
| `execution/overnight_guardrails.py` | 14 stmts (2026-11-25) | **0%, re-measured 2026-11-25** in the coverage-wave-2 full offline run. Its docstring still says it is not wired into the order path, so it is still dead code. | Low today / High if wired in untested. | Open: add tests before anyone wires it in. |
| ~~`reporting/pairs_snapshot.py`~~ | — | **Stale row, corrected 2026-11-25:** archived to `legacy/reporting/pairs_snapshot.py` with the Pairs radar (2026-10). `legacy/` is not collected or measured. | — | — |
| `data/rag_index.py` | 428 (181 stmts) | **21% (measured) — lower than expected given it has an owning `tests/test_rag_index.py`.** Illustrates a general pattern this round surfaced: a real, passing test file does not guarantee high statement coverage — `test_rag_index.py` exercises construction/insertion/search happy paths (the Round-1/Round-2 libomp-collision fix's own concern) but leaves much of the FAISS-index-management and error-branch surface unexercised. | Low-Medium — sentiment-document archive, not trading-critical. | Open, lower priority — see Phase 6. |
| ~~`volatility/bootstrap_iv_history.py`~~ | — | **Closed 2026-09, then archived** to `legacy/volatility/bootstrap_iv_history.py` with the options desk. The provenance fix it prompted (`iv_history.source`, `tests/test_iv_history_provenance.py`) is recorded in `docs/known_issues/bootstrap_iv_history_provenance_fabrication_risk.md`. | — | — |
| `scripts/auditor/stockpy_codebase_auditor.py` | 927 | **Untestable-by-measurement (excluded from `.coveragerc` via the `scripts/*` omit) + zero test file — new 2026-08-05 finding.** A second, independent, stdlib-only static codebase auditor (10 audit areas: architecture, security, config, data pipeline, strategy, backtesting, Robinhood/execution safety, error handling, code quality, known-issue heuristics) — not wired into CI, `make verify`, or any other script; the `scripts/*` coverage omit means a regression here would never show up as a coverage drop either. Read-only/non-destructive (parses via `ast`, never imports/executes audited code), so the blast radius of a bug is "silently misses findings," not "crashes/corrupts something." | Medium — a second, newer instance of exactly the "big non-pytest static auditor" pattern `Gravity AI Review Suite.py` already represents, without that file's compensating traceability investigation (Phase 5) having been done for it yet. | Open — see Phase 6. |
| `cli_introspect/targets.py` / `cli_introspect/capture.py` | 39 / 143 (9 / 64 stmts) | **0% / 39% (measured) — lower than the "solid" characterization a same-named `test_cli_introspect.py` file would suggest.** The 10 end-to-end subprocess-capture tests exercise the happy path of a couple of manifest targets; most of the module's branch/error-handling surface (and `targets.py` entirely) isn't reached. | Low — build-tooling for the command manifest, not trading-critical. | Open, low priority. |

---

## Recommendations — prioritized roadmap

### Phase 1 — Coverage tooling + this document *(done)*
- Added `pytest-cov` (requirements.txt) and `.coveragerc` (source scoping, sensible omits for
  `tests/`, `.venv/`, GUI render code) so `pytest --cov` produces real numbers.
- Landed this analysis document as the shared reference for the roadmap.

### Phase 2 — Continuous integration *(done, reconciled with a concurrent change)*
- An independent change added `.github/workflows/ci.yml` (offline suite, `-m "not network"`,
  Python 3.12) while this work was in flight. Rather than land a duplicate workflow, this change
  extends that one with `--cov`/coverage-summary steps instead of adding `tests.yml`.
- No coverage floor yet — this baseline measurement is the first step toward one.

### Phase 3 — Write the owning test files *(done — 5 of the original 6; `reporting_engine.py` deleted upstream)*
Closed the highest risk × gap items:
1. `test_simulation_engine.py` — restores the "prove strategies here" gate (258 lines → 81%).
2. ~~`test_reporting_engine.py`~~ — moot; `reporting_engine.py` was deleted upstream as dead code
   before this landed.
3. `test_evaluation_engine.py` (43%; 85% as of 2026-11-25), `test_main_orchestrator.py` (51% then; 67% after Phase 7), `test_strategy_engine.py`
   (76%) — pin the large orchestration/evaluation/signal surfaces directly rather than incidentally.
4. `test_research_engine.py` (89%) — covers sector/dividend/leverage/momentum-slope/slippage/
   options-vol-edge/CoVaR known-answer cases.

### Phase 4 — Long tail + ratchet *(all items closed via Phase 5 below)*
- ~~Register `@pytest.mark.slow` in `pytest.ini`~~ — **done** (both `network` and `slow` are now
  registered markers).
- ~~GUI panel helpers~~ and ~~`data/robinhood_client.py`~~ — the latter **done** (94%, Phase 5); the
  former partially done (the `gravity_audit.py` pure helpers), remaining ~18 panels still open — see
  the module-level table.
- ~~Resolve the stray root files~~ — **done**, as a deletion (both `test_gravity.py` and
  `test_mock_abc.py` turned out to be dead weight, not genuine gaps — see the hygiene section above).
- ~~Coverage-floor ratchet in CI~~ — **done**, `fail_under = 58` in `.coveragerc` — see Phase 5 item 8.

### Phase 5 — Findings from the 2026-07-14 re-audit
Ranked by risk × gap, reflecting how the codebase evolved since Phase 3. First implementation pass
(same day) landed items 2 and 6, plus the stray-root-file half of item 5:

1. **Mirror `Gravity AI Review Suite.py`'s highest-value `step_*` invariants into pytest** —
   **investigation complete (2 rounds, 38 of ~50 total step blocks read), 3 of 4 confirmed genuine
   gaps mirrored, 1 deferred.** Round 1 (20 steps, `step_61`–`step_91`, the later Tier/Task-numbered
   audits) found every one already independently covered by a dedicated test file — e.g.
   `step_78_advisory_agent_audit` ↔ `tests/test_advisory_agent.py`,
   `step_89_rolling_beta_lookahead_audit` ↔ `tests/test_indicators_lookahead.py`. Round 2 (18 steps,
   the earlier `step_1`–`step_40`/`step_45`/`step_58` inline-block layer, chosen because
   `tests/test_gravity_mirrored_invariants.py`'s own precedent found its 2 gaps exactly there) found
   the SAME result — near-total, often stricter, existing coverage (CPCV/PBO/DSR deployability, the
   full Kelly/vol-target sizing stack, the HMM regime detector, the tail-scenario stress gate, and all
   six bugs in the 2026-06 regression audit were each independently and thoroughly covered). This
   revises the original framing entirely: the file having zero tests of its own never meant its
   checked behaviors were untested — the real, and much smaller, gap was verified traceability.
   **The 4 genuine gaps found across both rounds, and their disposition:**
   - `step_72` check 8 — `CANONICAL_REGIMES` cross-checked against `dto_models.MacroEconomicDTO`'s
     actual regime strings (existing tests only compared two hardcoded literal sets, tautologically).
     **Mirrored**: `tests/test_signal_weight_validation.py::TestCanonicalRegimesMatchMacroEconomicDTO`
     (5 tests, one per real regime-triggering scenario, constructing a real DTO for each).
   - `settings.DRY_RUN`'s default (`False`) — the safety-critical master switch gating
     `OrderManager._submit_with_retry`, asserted nowhere despite `test_settings.py::test_settings_defaults`
     covering many other defaults. **Mirrored**: one-line addition to that existing test.
   - `TieredCostModel.estimate_round_trip_cost()` — never called by any test (only its constituent
     `calculate_cost()` was); encodes a real behavioral point (sec_fee/taf come from the sell leg
     only, not double-counted). **Mirrored**: `tests/test_cost_model.py::test_estimate_round_trip_cost_aapl`
     + a zero-trade-value no-division-by-zero test.
   - A zero-`position_size`→`$10,000` default guard in `pipeline/production_steps.py::StrategyEvalStep`
     (~line 750-756) — real behavioral half of the documented 2026-06 crash-fix; only checked today via
     a fragile source-string grep (in Gravity itself). **Deferred, not mirrored**: `StrategyEvalStep.run()`
     is a ~450-line synchronous method with many real engine dependencies (`StrategyEngine`,
     `EvaluationEngine`, `ml.meta_bootstrap`, `global_registry.run_pre_compute`, …) — exercising it
     end-to-end just to reach one defensive-default branch is disproportionate effort relative to the
     other three closed gaps. A future pass could extract this guard into a small pure function
     (`ctx.dashboard_df` in, mutated `position_size` column out) to make it cheaply testable in
     isolation — that refactor is out of scope for a coverage-only change.
   Remaining low-value: `step_82`–`step_86` (LLM/AI-panel audits) and the confirmed cosmetic duplicate
   step-numbering ("STEP 22"/"STEP 23" each label two unrelated audits internally) were not
   investigated further given how consistently the pattern held across 38 already-checked steps.
2. ~~Unit test `gui/panels/gravity_audit.py::_derive_step_status` and `::_parse_trailing_json`.~~
   **Done** — `tests/test_gravity_audit_panel_helpers.py` (27 tests). The other ~18 render-wrapper
   panels' pure helpers remain open (see item 5).
3. ~~Owning test for `ai_verification_prompts.py`'s `GravityAIAuditor` class~~ **done** (91% via
   `tests/test_ai_verification_prompts.py`, 15 tests) — see the module-level table for a correction to
   this doc's original characterization of what the class actually does.
4. ~~`investyo_mcp_server.py`~~ **done** (84% via `tests/test_investyo_mcp_server.py`, 99 tests), up
   from 0%. Also caught and fixed two real, previously-shipped-broken tools along the way — see the
   module-level table for detail.
5. **Carry forward from Phase 4:** ~~`data/robinhood_client.py` owning test~~ **done** (94% via
   `tests/test_robinhood_client.py`, 37 tests). The broader GUI render-wrapper panel helper
   extraction beyond the two functions closed in item 2 remains *not yet started* — 18 panels remain.
   ~~The stray-root-file rehoming~~ **done**, as a deletion rather than a rehome — see the hygiene
   section above for why both files turned out to be dead weight rather than genuine gaps.
6. ~~`alerting_mcp/notifier.py` + `mcp_remote_adapter.py`~~ — **done**, `tests/test_alerting_mcp_notifier.py`
   (21 tests) + `tests/test_mcp_remote_adapter.py` (3 tests). See the module-level table for a real bug
   this caught in the *tests'* own mocking approach (not the source) along the way.
7. ~~`webapp/` (Pilots PWA) component tests~~ **fully done.** Closed in three waves: this branch added
   `@testing-library/react` (previously absent; component tests were structurally impossible before
   this) and tests for `format.ts` + `FollowModal.tsx`; concurrently on `main` (a different session,
   PRs #266–#268, reconciled in by rebase) a more complete effort shipped `Marketplace`/`PilotDetail`/
   `Portfolio`/`client.ts` coverage, live-verified against a real running backend; then `Onboarding.tsx`
   + `onboarding.ts` (the last screen and its localStorage completion-marker module) were closed out as
   a direct follow-up — see the module-level table for full detail. Net: every screen now has a test
   file, 100 tests total across 9 files.
8. ~~Coverage-floor ratchet in CI~~ **done** — `.coveragerc` now sets `fail_under = 58`, a few points
   below the measured whole-suite baseline (61%, `pytest -m "not network" --cov`, verified this pass:
   passes cleanly at current coverage, verified to actually fail — non-test-failure exit code 1 — when
   coverage genuinely drops below the floor). `ci.yml` needed no changes beyond a clarifying comment,
   since `--cov` already reads `.coveragerc` and pytest-cov enforces `fail_under` automatically.

**Bonus finding, not in the original Phase 5 list:** verifying the full offline suite after the above
changes surfaced `tests/test_harness_buyhold.py` making a real, unmarked live network call to
yfinance — fixed by adding `@pytest.mark.network` (see hygiene section above). Also verified: the full
`pytest -m "not network"` suite is green after every change in this pass (5,025 collected, 0 failures).

### Phase 6 — Findings from the 2026-08-05 re-audit

Methodology this round differed from Phase 5 in one deliberate way, and it's worth stating up front
because it changed what counted as a "real" finding. A local `pytest -m "not network" -n auto --cov`
run in this sandboxed dev environment produced 7 test failures and a coverage number corrupted to 14%
by repeated `pytest-xdist` worker crashes (`node down: not properly terminated`). Rather than take
that at face value, each failure was individually re-run in isolation to separate genuine bugs from
local-environment artifacts:

- **2 of the 7 ("failures") were pure invocation mistakes, not codebase bugs.**
  `test_refresh_validations.py::TestRunValidations::test_all_registered_adapters_run_end_to_end` (a
  ~5-minute real `STRATEGY_REGISTRY` sweep) and `test_train_lgbm.py::test_training_produces_model_and_real_metrics`
  (pinned via `@pytest.mark.xdist_group("train_lgbm")` to build its shared fixture once) both pass
  cleanly in isolation. Reproducing them requires the exact flags `ci.yml`'s `test-slow` job uses
  (`--dist=loadgroup`, `--timeout=600`) — this local run used neither, so the "failures" were an
  artifact of a simplified reproduction, not a real gap. **Lesson for future re-audits: replicate CI's
  exact per-job flags (marker filter, `--dist`, `--timeout`) before trusting a local coverage run's
  failures as real.**
- **1 of the 7 (`test_edgar_fundamentals.py::TestThreadSafety::test_throttle_serializes_request_issuance`)
  passes cleanly and fast (0.22s) alone** and doesn't appear anywhere (slow list or failure list) in the
  real CI log for the current HEAD — almost certainly collateral misattribution from a crashed sibling
  xdist worker, not a real flake.
- **The remaining 4 (all in `tests/test_data_api_chat.py::TestContextField`) were a genuine, confirmed,
  reproducible bug** — see below.

#### The `_iter_blocking` StopIteration hang — found, confirmed, and fixed

`api/data_api.py::_iter_blocking()` bridges a synchronous LLM-SDK stream iterator into an async
generator via `await loop.run_in_executor(None, next, it)`, relying on `except StopIteration: return`
to detect exhaustion. This is a **known, documented Python/asyncio hazard**: `asyncio.Future.set_exception()`
explicitly refuses to accept `StopIteration` (`TypeError: StopIteration interacts badly with generators
and cannot be raised into a Future` — PEP 479-related), so when the wrapped iterator is exhausted inside
the executor thread, the internal future-chaining callback that would normally deliver that exception
back to the awaiting coroutine raises instead, and the `await` **hangs forever** rather than completing
with an error. Confirmed with a minimal, isolated repro script reproducing the exact `TypeError` and the
subsequent permanent hang (needed `asyncio.wait_for(..., timeout=8)` to terminate at all).

This is exactly the code path `tests/test_data_api_chat.py::TestContextField`'s four Gemini/Anthropic
"context field" tests hit — their fake SDK modules return `iter([])` (zero chunks; the tests only need to
inspect the call kwargs, not exercise real streaming), which is precisely the exhausted-iterator case.
Under `--timeout=180 --timeout-method=thread`, pytest-timeout's watchdog detects the hang and force-kills
the whole worker process (`os._exit()`), which is exactly what pytest-xdist reports as
`"worker crashed while running <test>"` — a failure mode that reads like flaky test infrastructure,
not a deterministic code bug, which is itself worth flagging (see the process recommendation below).

**Fixed** by replacing the bare `next(it)` with `next(it, SENTINEL)` (a sentinel default) so the
executor call never raises `StopIteration` in the first place — verified via the same repro script (both
the empty- and non-empty-iterator cases now complete correctly with no hang) and via the real test suite
(`tests/test_data_api_chat.py` — all 10 tests, including the 4 previously-hanging ones — now pass in
2.24s; the broader `test_data_api.py`/`test_data_api_ai*.py` suite — 96 tests — also passes; `ruff
--select=F821,F822,F823,E9` clean).

**Important honesty check on how this fits into the "is CI currently broken" question — it doesn't:**
pulling the actual GitHub Actions job log for `test (offline suite)` on the current `main` HEAD (commit
`45ad294`, [run 30997767741](https://github.com/kevinmarko/Stockpy/actions/runs/30997767741)) shows
**9,188 passed, 0 failed, 25 skipped, 68.42% coverage** — `test_data_api_chat.py` is not in the failure
list, the slowest-50 list, or anywhere flagged. The hang is real and the fix is correct and safe (a
pure, behavior-preserving change verified not to affect the non-exhausted-iterator case), but it did not
reproduce on the pinned CI runner (Python 3.12.13) for this exact commit the way it did in this
sandboxed local environment (Python 3.12.3) — plausibly because whichever exception actually propagates
out of the broken `Future.set_exception()` path differs subtly across CPython patch versions, and any
non-`StopIteration` exception would be caught by `chat_endpoint`'s own outer `except Exception`, letting
the stream complete (with a swallowed error) rather than hang. **The fix is applied regardless**, because
the underlying hazard — a real Gemini/Anthropic stream that happens to return zero chunks before
completing (a network hiccup, an immediate content-filter rejection) — hitting this exact code path in
*production*, on *any* Python patch version where the hang manifests, would silently pin a live
request/executor-thread pair forever. Relying on undefined, version-sensitive behavior for whether an
edge case hangs vs. silently degrades is not a acceptable place to leave a paid-LLM-calling streaming
endpoint.

**Process recommendation this finding motivates:** a `pytest-xdist` `"worker crashed while running X"`
message should be treated with the same seriousness as a plain assertion failure, not written off as
"CI/infra flakiness" — in this case it was the only visible symptom of a genuine, fixable bug. Consider
adding a note to this effect near `ci.yml`'s worker-count/timeout configuration.

#### New zero/low-coverage modules (ground-truth, from the real CI coverage report)

Pulling the complete, authoritative coverage table from the same CI run (rather than a locally-reproduced
one) surfaced several genuine, previously undocumented gaps — added to the module-level table above:
`engine/llm_commentary.py` (0%), `engine/opal_research.py` (0%), `execution/overnight_guardrails.py`
(0%, confirmed dead code), `volatility/bootstrap_iv_history.py` (0%), `reporting/pairs_snapshot.py`
(15%), `data/rag_index.py` (21%, despite an owning test file — see the general lesson below),
`cli_introspect/targets.py` (0%)/`cli_introspect/capture.py` (39%), and `scripts/auditor/stockpy_codebase_auditor.py`
(a 927-line, brand-new, second static codebase auditor with zero tests, excluded from coverage
measurement entirely by the `scripts/*` omit rule, and not wired into CI/`make verify`/anything else).

**General lesson surfaced by `data/rag_index.py`, `cli_introspect/`, and similar cases:** "has an owning
`test_*.py` file" and "high statement coverage" are not the same claim. A real, passing, well-scoped test
file can still leave the bulk of a module's error-handling/branch surface unexercised if it only proves
out the happy path. The source-vs-test inventory approach used in Phase 3-5 (does a test file reference
this module at all?) is a good first filter but should be periodically cross-checked against real
`pytest-cov` numbers, which is exactly what surfaced this gap between "solid" (by the import-reference
heuristic) and 21% (by actual statement execution).

#### `.coveragerc` vs. this doc's own stated intent — a real discrepancy

Phase 1's own description of `.coveragerc` claims "sensible omits for `tests/`, `.venv/`, **GUI render
code**." The actual `.coveragerc` `omit` list is `tests/*, .venv/*, */__pycache__/*, gravity/*, scripts/*,
setup.py, conftest.py, */conftest.py` — **there is no `gui/*` entry**. The ~19 `gui/panels/*.py`
render-wrapper files therefore ARE included in the measured 68.42% total, each sitting between 5% and
46% statement coverage (Streamlit rendering code is inherently hard to unit-test without something like
`streamlit.testing.v1.AppTest`, which a few panels have started adopting — see
`tests/test_ai_control_center.py`). This is a genuine open question, not a bug to silently fix either
way: either (a) `.coveragerc` should gain the `gui/panels/*` omit this doc has claimed exists since
Phase 1 (which would raise the reported TOTAL, giving a cleaner signal on the engine/signal/execution
code that actually trades money), or (b) the omission was never really the intent and GUI panels should
continue being pulled toward real coverage via the pure-helper-extraction pattern already underway (11 of
18 panels have some direct helper-level test now, per the current pass's investigation) — in which case
this doc's Phase 1 description should be corrected instead. **Recommendation: (b)** — continuing the
extraction pattern is real, in-progress, forward progress with a proven track record (a real bug was
caught in `gravity_audit.py`'s `_derive_step_status` this way); adding a blanket omit would erase that
signal. But the doc's Phase 1 text should be corrected to stop claiming an omit that doesn't exist.

#### webapp/ — re-measured, no longer "fully done"

The Phase 5 "fully done, every screen has a test file" claim is now stale purely because the app grew:
**39 of 45 screens** and **36 of 55 components** have test files today (was 100% of a smaller app).
Untested screens: `SettingsBrokers.tsx`, `SettingsData.tsx` (1,075 lines — the single largest untested
webapp file), `SettingsGeneral.tsx`, `SettingsModules.tsx`, `SettingsLayout.tsx` (thin shell),
`SettingsUniverse.tsx` (trivial). Untested components include `charts.tsx` (859 lines — the largest
untested file in `components/`; its sibling `ui.tsx` does have `ui.test.tsx`), `BottomNavigation.tsx`
(216 lines — core mobile nav, notable given this codebase has previously flagged mobile
nav-reachability as a recurring failure mode), and 17 others. Separately: **webapp has no coverage
tool or enforced threshold at all** (`package.json`'s `test` script is a bare `vitest run`, no
`--coverage`, no `@vitest/coverage-v8`/`-istanbul` dependency, no `coverage` key in `vite.config.ts`'s
`test` block) — unlike the Python side's ratcheted `.coveragerc` floor, nothing stops webapp coverage
from silently regressing. The mock/live API parity guarantee (`client.ts`'s `export const api: typeof
liveApi = USE_MOCK ? mockApi : liveApi`) is enforced only at TypeScript compile time, not by a runtime
`vitest` assertion — a small `Object.keys(mockApi)` vs `Object.keys(liveApi)` cross-check test would make
this guarantee visible in test output and catch the one blind spot the type annotation can't (an extra,
unused method on `mockApi`).

#### A verification gap automated tests structurally cannot close

`docs/known_issues/robinhood_device_approval_login_hang_risk.md` already documents this honestly and
in detail, but it's worth surfacing here explicitly as a *test-coverage* finding rather than leaving it
buried in a known-issues doc: the subprocess/deadline/kill-escalation plumbing around Robinhood's
device-approval login is fully unit-tested (`tests/test_robinhood_login.py`, against a stub worker that
deliberately hangs), but the actual real-world behavior this design rests on — that omitting `mfa_code`
triggers a genuine push challenge, that a real approval tap flips `get_prompts_status` within the
180s deadline, whether a denial is distinguishable from an ignored prompt, and whether repeated attempts
trigger Robinhood-side rate-limiting — **cannot be exercised by any pytest test**, sandboxed or otherwise,
without a real Robinhood account and a real phone. **Recommendation:** maintain this as an explicit
manual verification checklist (a short runbook entry, not a pytest file) that gets walked through once
against a real account before this login path is treated as fully proven rather than "correct by
construction" — and note in `docs/RUNBOOK.md` that this is the one login-path risk automated coverage
cannot retire.

#### Recommendations — prioritized

1. **(Done as part of this pass)** Fix `_iter_blocking`'s `StopIteration`/`run_in_executor` hang in
   `api/data_api.py` — see above.
2. **`engine/llm_commentary.py` / `engine/opal_research.py` (0%, cheap)** — both are thin CLI wrappers
   around already-tested logic; a basic argv-parsing + happy-path smoke test each (following the pattern
   `tests/test_investyo_mcp_server.py` used for similar subprocess-wrapping tools) would close both for
   low effort.
3. **`scripts/auditor/stockpy_codebase_auditor.py` (927 lines, 0%)** — the highest-value target this
   round after the confirmed bug fix. Stdlib-only, pure static analysis (`ast`-based), fully
   deterministic given a fixture directory tree — should be cheap to test thoroughly (construct small
   fixture trees per audit area, assert findings/severities/exit-code-vs-`--fail-on` behavior) without
   needing the same two-round traceability investigation `Gravity AI Review Suite.py` required, since
   this file is small enough to test directly rather than mirror.
4. **`execution/overnight_guardrails.py` (47 lines, dead code, 0%)** — either add tests now, before it's
   wired into the live order path (so the wiring PR isn't the first time its logic is exercised), or
   explicitly flag it as shelved/experimental in a code comment so a future reader doesn't assume
   "execution-facing name" implies "already proven."
5. **`reporting/pairs_snapshot.py` writer-side tests (15%)** — schema, rounding, and NaN-honesty tests
   for the writer, mirroring the rigor `pilots/pairs.py`'s reader-side fixture already has.
6. **`volatility/bootstrap_iv_history.py` (0%)** — **Done (2026-09)**: `tests/test_iv_history_provenance.py`
   covers `main()` end-to-end plus the provenance-tagging fix that closed the underlying fabrication risk
   this row flagged (see `docs/known_issues/bootstrap_iv_history_provenance_fabrication_risk.md`).
7. **webapp: `charts.tsx`, the four real `Settings*` sub-screens, `BottomNavigation.tsx`** — the highest
   remaining untested surface in webapp by line count and, for `BottomNavigation.tsx`, by known
   failure-mode history (mobile nav-reachability).
8. **webapp: add a coverage tool + threshold** (`@vitest/coverage-v8` + a `coverage` block in
   `vite.config.ts`'s `test` config) so webapp gets the same ratchet-against-regression the Python side
   already has.
9. **webapp: formalize the mock/live API parity check as an explicit `vitest` test**, not only a
   compile-time type annotation — closes the one blind spot (an unused extra method on `mockApi`) the
   `typeof liveApi` annotation can't catch, and makes the guarantee visible in test output.
10. **Continue the GUI panel pure-helper extraction** — `options_matrix.py`, `ai_insights.py`,
    `prompt_registry.py`, `live_inventory.py` remain the four panels with genuinely zero test attention
    of any kind (`options_matrix.py::_compute_directive_row` and `prompt_registry.py::_pr_resolve_source`
    are the two highest-value single targets — both real multi-branch classification/resolution logic).
    `validation_lab.py::_summary_row` is a near-miss: the panel has a test file, but it only proves the
    render function is importable, never touching this obviously-testable pure helper.
11. **Raise `.coveragerc`'s `fail_under` floor** from 58 toward the real 68.42% baseline (with margin,
    e.g. 63-65) now that real coverage has moved well past the old floor — the ratchet's own comment
    says to do this as coverage improves; it hasn't been revisited since Phase 5. Resolve the GUI-omit
    documentation-vs-config discrepancy above at the same time (recommended: correct the doc, keep the
    panels measured).
12. **Add the manual Robinhood device-approval verification checklist** to `docs/RUNBOOK.md` — the one
    login-path risk this codebase's own known-issues doc already flags as unverifiable by pytest alone.

### Phase 7 — `main_orchestrator.py` residual branches (T3, 2026-11-25)

**Measurement.** The 51% figure above was stale in both directions. The module has grown to 3,518
lines / 1,310 statements, and "coverage via the owning file" and "coverage by the suite" are now very
different numbers, because more than 100 test files import `main_orchestrator` (the broker path alone
has `tests/test_execute_broker_orders.py`, `tests/test_paper_entry_rules.py` and
`tests/test_entry_decision_orchestrator_hooks.py`). Both were measured on the same tree:

| Scope | Command | Before | After |
|-------|---------|--------|-------|
| Owning file only | `.venv/bin/python -m pytest tests/test_main_orchestrator.py --cov=main_orchestrator --cov-report=term-missing -q` | 24% (961 of 1,310 statements missed) | **67%** (400 missed) |
| Every test file that imports the module | the same, over `grep -l main_orchestrator tests/test_*.py`, `-m "not network and not slow" -n 4 --dist loadgroup` | 89% (151 missed) | **98%** (24 missed) |

The second number is the honest one: it is what nothing in the suite runs. The new tests (section 10 of
`tests/test_main_orchestrator.py`) were written against that list, not against the owning-file list,
so they don't duplicate what other files already pin. They cover the data-freshness gate
(`_mark_data_refreshed` / `_data_is_fresh`, including a future-dated marker), `run_pipeline`'s
inner-context wiring (observe-only symbols, fabricated macro keys), `_kelly_ledger_has_model_history`,
the error arms of the pure order helpers (`_fill_cash_delta`, `_tag_regime_gates_skipped`,
`_paper_regime_floor_rows`, `_regime_veto_verdict`, `_would_be_weight`, the entry-decision
recorder/publisher), the snapshot helpers and the rotation failure, `_validate_dashboard`'s
non-`SchemaErrors` path, every degrade arm of `_build_daily_summary`, `_main_body_impl`'s freshness
skip and its summary and synthetic-progress failures, `main()`'s dry-run merge and heartbeat
cancellation, and nine `_execute_broker_orders` branches (an unreadable account, the kill switch on an
exit, a failing exit, a row with no symbol, an entry rule that raises, the earnings blackout with no BUY
candidates, a risk-on BUY under the paper regime veto, and a failing order in the priority-queue
drain, with the entry log off and on). All run offline: the broker tests use the in-memory `MockBroker`
stack of `tests/test_execute_broker_orders.py`, stores are hand-written fakes, and fakes with
properties are hand-written classes, not bare `MagicMock`.

**No bug found.** One test first failed on a timezone-aware `exit_ts` fixture in
`_build_daily_summary` (a naive `Timestamp` compared against an aware column matches nothing). That is
not a production bug: `TransactionsStore.close_trade` always stores `exit_ts` as naive UTC, so the
fixture was corrected to match the store.

**Not testable offline** (of the 24 statements still missed suite-wide):

- **Lines 17–23, the `__main__` venv re-exec.** It runs only when the file is the process's main
  module, and it starts a second interpreter (`subprocess.call` + `sys.exit`). Testing it means
  launching a child process, and this repo collects no coverage from child processes.
- **Lines 3487–3511, the CLI block** (`argparse`, `asyncio.run(main(...))`, the
  `PipelineFatalError` → exit 1 conversion). Same reason: `__main__` only. What it calls is covered:
  `main()` (section 10) and `_validate_dashboard`'s strict raise (`tests/test_dashboard_validation.py`).
- **Lines 49–50 and 52–55, the import-time TensorFlow guard (historical: deleted in 2026-12 with the CNN-LSTM archive, so this exclusion no longer exists).** It ran once, when the module is first
  imported, before any test body. Reaching the other arms (an unreadable setting, isolation off) means
  re-importing the module with a different setting, and a reload rebinds module globals
  (`settings`, `telemetry`, the `PipelineFatalError` class) that 100+ test modules hold references to.
  TensorFlow is also an optional dependency that the test environment doesn't install.

**Defensive arm left uncovered:** lines 2622–2623, `_json_safe`'s `except` around `import numpy`.
NumPy is a hard dependency, so the import cannot fail in a real run, and forcing it would mean
breaking `sys.modules` for the whole worker.

### Phase 8 — Coverage wave 2: execution and pipeline gaps (2026-11-25)

**Baseline (measured once).** Full offline suite on HEAD `2ff661929`, `-m "not network and not slow" -n 3`
with `--cov` over `pilots`, `execution`, `pipeline`, `signals`, `sizing`, `regime`, `validation` and the
five core engine modules: 19,871 passed, 9 failed (pre-existing: `test_gemini_live_chat.py` auth/gating,
the stale generated settings census/liveness artifacts, and `test_rag_index.py`'s real-FAISS subprocess),
16 skipped. **Over those packages: 36,184 statements, 3,147 missed, 91% (branch coverage on).** That
91% is for the measured packages only, not the repo-wide figure in the table above.

**Picks.** Ranked by missed statements, weighted by risk (execution, sizing, pipeline and validation
first): `pipeline/production_steps.py` (2,296 stmts, 280 missed, 87%, the most missed of any module),
`execution/rule_arm_sleeves.py` (1,221 stmts, 155 missed, 86%), and `execution/kill_switch.py`
(105 stmts, 40 missed, **57%**, the lowest of any safety gate). The agentic modules and
`queue_builder.py` were left out because they are on the real-money path.

| Module | Re-measure command (owning files only) | Before | After |
|--------|----------------------------------------|--------|-------|
| `execution/kill_switch.py` | `pytest tests/test_kill_switch.py [tests/test_kill_switch_cli.py] --cov=execution.kill_switch` | 54% (43 missed) | **98%** (1 missed: the `__main__` guard) |

**Re-measured over the full offline suite (2026-11-25, cloud, `-n 4`, branch coverage on).** Same command
as the baseline, `--cov` narrowed to the three picks: 20,187 passed, 7 failed (the same pre-existing
`test_gemini_live_chat.py` and stale-generated-artifact failures as the baseline), 29 skipped, 2 xfailed.

| Module | Before (full suite) | After (full suite) | New test file |
|--------|---------------------|--------------------|---------------|
| `pipeline/production_steps.py` | 2,296 stmts, 280 missed, 87% | **134 missed, 94%** | `tests/test_production_steps_coverage_wave2.py` (236 tests) |
| `execution/rule_arm_sleeves.py` | 1,221 stmts, 155 missed, 86% | **77 missed, 93%** | `tests/test_rule_arm_sleeves_coverage_wave2.py` |
| `execution/kill_switch.py` | 105 stmts, 40 missed, 57% | **1 missed, 98%** | `tests/test_kill_switch_cli.py` |

`tests/test_production_steps_coverage_wave2.py` covers the degraded and fail-closed branches the other
`test_production_steps_*` files miss: `AgenticQueueStep` in each queue mode and its shadow writers (an
advisory-source failure composes no queue), the forward-test, module and rule-arm sleeve steps
(synthetic and abandoned cycles never call a runner; a timeout stops ordering), `RuleShadowStep`'s
timeout, the inner `MacroStep`/`ProcessingStep`/`ForecastingStep` and `AdvisoryOverlayStep` failure
paths, the rule-study observe pass, dynamic signal-weight and module-score publishing, symbol ratings,
the FMP economic-calendar and sector feeds, the state-snapshot gates, the broker clock helpers, the trend/volatility step's term-structure
feed, and the FMP analyst/earnings/insider overlays (an unreadable archive leaves every column NaN, an
empty frame never opens the store, the shared feed deadline never starves the last feed). No bug found.

**One real bug, pinned as two strict xfails, production code unchanged:**
`execution/rule_arm_sleeves.py::_utc` checks `isinstance(dt, datetime)` before `pd.isna`, and `pd.NaT`
is a `datetime` instance, so `_utc(pd.NaT)` returns `NaT` instead of `None`. Downstream,
`_shadow_control_open_at` then records a `NaT` as a leg's decision time instead of leaving the symbol
with no known time. Paper-only (rule-arm sleeves), never the Robinhood queue. Tests:
`TestUtcAndNumbers::test_nat_is_unknown_none` and `test_an_unknown_source_entry_ts_records_no_time`.
When it is fixed, both xfails flip to XPASS and fail, which is the reminder to drop the markers.

`tests/test_kill_switch_cli.py` covers the `python -m execution.kill_switch` CLI (every command, the
`--status` output with both switches on, off, and with empty hand-touched sentinels, and the argparse
rejection of zero or two commands), the unreadable-sentinel paths (a sentinel that is a directory, or
whose read raises, still reads ACTIVE, with a blank reason, never "trading allowed"), the no-op
`deactivate_soft_halt()`, and `FLATTEN_ON_KILL` (the proposal goes to the sentinel's directory, and a
failing proposal never undoes the activation). No bug found.
