# Batch review 13 fixes (2026-11-30)

An independent post-merge review of PRs #1561-#1566 and #1572-#1576 raised 19
findings (br001-br019). Each was checked against `origin/main` before it was
fixed. br015 (the lab `started` flag compared a UTC date with the ET start
date) is fixed in the separate PR #1575 and is not repeated here. Every fix
below has a regression test that fails on the code before the fix.

## Safety and honesty

| Id | Where | What was wrong | Fix |
|----|-------|----------------|-----|
| br011 | `shared/orchestrator_runner.py::launch_orchestrator` | A 409 `already_running` with no verifiable run id (unparseable body, `/run/latest` not queued/running or unreadable) fell back to spawning `main_orchestrator.py`: a second, concurrent cycle on the same paper ledger while the daemon's cycle was running. | It now raises `RuntimeError` (`_daemon_trigger_failure_message`), as `launch_daemon_cycle` already did. The pinned test that expected the fallback now expects the refusal. |
| br003 | `ml/meta_bootstrap.py::bootstrap_meta_registry` | Revocation ran on every id that did not register this call, including after a transient registry or pickle read error. An empty meta registry reads as P=1.0, so an I/O glitch removed `meta_hard_gate` for that cycle (fail open). | Revocation only on definitive outcomes: flag off, a registry row read as non-deployable, `load_latest` returned None, incompatible features. A registry read error, a `load_latest` exception or a `register()` exception keeps the earlier registration and logs a warning. Nothing new registers on an unreadable registry. |
| br001 | `data/sentiment_sources.py::_edgar_filing_stamp` | `acceptanceDateTime` was read as UTC. SEC index pages show acceptance times in Eastern time; if the feed appends `Z` to an ET wall clock, a 16:05 ET 8-K was stamped 12:05 ET, inside the session (lookahead). The timezone was not verified. | The wall clock is read both as America/New_York and as UTC and the later instant is used, so the stamp can never precede publication whichever convention the feed uses. |
| br012 | `validation/pbo_basis.py`, both report templates, `scripts/preflight_check.py`, `scripts/refresh_validations.py`, `investyo_mcp_server.py`, webapp `format.ts`, `StrategyHealth.tsx`, `ui.tsx`, `Comparison.tsx`, `ValidationTrend.tsx` | A one-trial run whose PBO is NaN (no measurable CPCV path, or no trials at all) was still labelled "single trial", and the reports and the Strategy Health chip said the gate "passes it by convention", although `deployable` had failed closed on the missing PBO. | Finiteness is checked first everywhere: `pbo_basis(n, pbo)` and `pbo_basis_of` return None for a null/NaN PBO, `format_pbo` returns "unavailable", the templates render N/A with a "fails closed" footer, and the webapp's `isSingleTrialPbo(basis, value)` takes the value as a required argument. A new Strategy Health mock card (Deep Value) shows the null-PBO case. |
| br002 | `investyo_mcp_server.py::run_stress_scenario_simulation` | An inner join (`dropna(how="any")`) dropped every day before one symbol's first bar for the whole book, so a later listing could erase the crash days while coverage still read 100%. | The replay aligns on the union of dates and renormalizes weights per day over the positions with a bar that day. Coverage is reported per day (range and partial-day count). It fails closed when any day's coverage is under 50% or the bars span under 80% of the window's business days. |
| br005 | `evaluation_engine.py::evaluate_portfolio` | `Robinhood Advice` was built from the pre-halt BUY ("Accumulate more"), so a heat-halted row showed `AVOID (HEAT LIMIT)` next to advice to accumulate. | The halted rows' advice is rewritten: "Fresh capital halted (portfolio heat limit)..." for a held name, "Entry halted by the portfolio heat limit" with no position. |
| br017 | `execution/rule_study_promotion.py::_apply` | The baseline check (`_baseline_reason`, e.g. S5's k_act check) ran only in `_decide`, against this process's possibly stale settings. An overlapping run that applied S2 (ATR 2.5 to 3.5) could let S5 write its trailing stop at a multiple S5 never measured. | `_apply` re-runs `_baseline_reason` on the post-claim fresh view and releases the slot as refused `baseline_changed` when it fails. The e2e test's fixture now gives the fresh view the same ".env" stand-ins as the process singleton. |
| br018 | `pilots/rule_study_lab.py::compute_promotions` | The README says the concurrent studies read dependent samples, so the bound is k·α, but the API still reported the independence-only 1 − Π(1 − α), which is lower. | It reports Σα capped at 1. The note, the webapp label and mock note, the type comment and the architecture docs say so. |
| br004 | `signals/news_catalyst.py::score_headlines` | A lexicon pass (pipeline None: FinBERT off, or transformers not loading) still read the FinBERT cache, so a cached FinBERT row overrode the lexicon decision and one cycle mixed two scorers. | The cache is enabled only with a pipeline: a lexicon pass neither reads nor writes it. |

## Scoreboard (`pilots/lab_scoreboard.py`, `webapp/src/components/LabScoreboard.tsx`)

| Id | What was wrong | Fix |
|----|----------------|-----|
| br007 | The control label printed the live control setting as arm A's value ("arm A = live setting X (3)"), which is wrong exactly when the study is paused on `control_setting_changed`. | The label shows arm A's registered value, plus "(live: X, differs)" when the live value differs. A sizing study's arm values are the identity-only ATR multiple, so there the live probe setting is shown labelled as live. |
| br008 | The summary tile's breakdown listed only seven statuses, so adopted, rolled-back and backtest-only rows were counted in the total but missing from the breakdown. | Every backend status is listed, and an unknown key is rendered rather than dropped, so the parts always sum to the count. |
| br009 | Every queue row was `not_started`, including `activation_unreadable` / `_stale` / `_orphan` (a broken activation holding a slot) and `active` with no card. | Only `queued` and `due` are `not_started`; the rest are `unavailable` with the queue reason and a pointer to RUNBOOK §3.27. |
| br010 | The main pipeline's `readable_on` reason said "the 50-trade target" as a literal. | It names the live freeze target, or "the track-record target" when it is unreadable. |

## Speed

| Id | Where | Fix |
|----|-------|-----|
| br013 | `cache/cache_store.py::cached` | The #1563 fix (f0335) stopped caching any empty result, so a genuinely empty answer (a non-dividend payer) hit the vendor on every call. Now None (the failed-fetch signal) is never cached and an empty container is cached for `EMPTY_RESULT_TTL` (1 hour, capped at the cadence TTL), never for the cadence's full 7/90/365 days, which was the f0335 bug. No production function uses `@cached` today, so there is no live effect. The empty cold-history marker in `get_history_incremental` was **not** done here: that function was off limits for this change (it was being changed in the then-open group E PR #1578, since merged). It remains a follow-up. **Follow-up done (2026-11-30):** on a cold cache, an empty full-history fetch now stores a marker in `cache_entries` (namespace `"<namespace>__empty_history"`, key = symbol) that answers with an empty frame for `min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)`. The empty frame is still never written to `history_cache` (f0335 kept), a `None` fetch caches nothing, and `clear(namespace)` drops the markers. Tests: `tests/test_cache_store.py::TestHistoryIncremental` (4 of the 5 new tests fail on the pre-fix code; the None guard fails on a mutant that marks None). |
| br014 | `engine/agent_sentiment.py::analyze_sentiment` | The blocking headline fetch and credibility scoring now run through `asyncio.to_thread`. The duplicate headline fetch (the agent's own tool plus this one) is unchanged. |
| br019 | `pipeline/advisory_inputs.py::build_context_extras` | The excursion pre-compute made one ledger query and one `filter_model_trades` call per symbol. It now makes one `get_trade_histories_batch` read and one filter on the combined frame per cycle (the filter's exclusions and round-trip merges are keyed on the symbol, so the result is the same). A failed read degrades to no excursion, as before. |

## Tests and docs

| Id | Where | Fix |
|----|-------|-----|
| br006 | `tests/test_evaluation_engine_review_fixes_2026_11_19.py` | The f0080 regression frames had no `strategy` column, so `filter_model_trades` dropped them before the parsing the test was meant to cover, and the test passed with the fix removed. They are now tagged `main_pipeline` and the test asserts the "unusable trade row" warning for both symbols. A mutation that removes the dead-letter now fails the test (the old test passed under it). |
| br016 | `docs/RUNBOOK.md` (paper lab, before the start) | "the orders Monday's first regular-hours cycle would send" now names the first regular-hours cycle of the start date (2026-12-01, a Tuesday). |

## Defaults and real-money effect

No setting default changed. `EMPTY_RESULT_TTL` is a module constant. The
advisory path and the Robinhood queue keep every gate; br003 makes the meta-label
gate stay on through a read error (stricter, not looser), and br011 refuses a
manual cycle that would have run beside the daemon's.
