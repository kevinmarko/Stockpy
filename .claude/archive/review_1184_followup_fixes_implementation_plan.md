# Review #1184 follow-up fixes — implementation plan

Source: the 2026-11-18 `/code-review` of commit `bad24fb` (#1184). Bug fixes only, so they're allowed
during the feature freeze. The work is split across four agents with **disjoint file ownership**, so
none of them edits the same file.

| # | Finding | Owner (model) | Files |
|---|---------|---------------|-------|
| 1 | FRED `limit=1` with the default `sort_order=asc` returns the OLDEST observation | A (Opus) | `data_engine.py` |
| 2 | FRED `"."`/NaN values pass as "available"; the kill switch fails open | A (Opus) | `data_engine.py`, `macro_engine.py` |
| 6 | as-of travels through a mutable side-channel on a shared DataEngine | A (Opus) | `data_engine.py`, `pipeline/advisory_inputs.py` |
| 7 | Fake FRED in the tests ignores `limit`/`sort_order` | A (Opus) | `tests/test_data_engine_macro_raw_as_of.py` + other FRED fakes |
| 4 | DGR CAGR is biased by a partial first year and stale years | B (Opus) | `dto_models.py` |
| 5a | `currentPrice` NaN blocks the `previousClose` fallback (DTO) | B (Opus) | `dto_models.py` |
| 3 | The DPH percent auto-correct is dimensionally wrong on dollar input | C (Sonnet) | `research_engine.py` |
| 5b | The same NaN-truthy price chain in `calculate_fundamental_metrics` | C (Sonnet) | `processing_engine.py` |
| 8 | Nested `_finite` redefined for every ticker; duplicate helper | C (Sonnet) | `processing_engine.py` |
| 9 | Redundant re-normalisation of `macro_data_as_of` | D (Sonnet) | `execution/regime_explainer.py` |

## Rules for every agent
- Edit only the files you own (and their tests). Don't commit — the lead integrates and commits.
- CONSTRAINT #4 (never fabricate) / #6 (fail closed): missing data becomes NaN/None/unavailable, and
  safety gates fail closed.
- Run the targeted `tests/test_<module>.py` files and show they pass.

## Documentation step
- `docs/known_issues/fred_limit_one_oldest_observation_2026_11.md` — a new write-up of #1/#2 (root
  cause, impact, fix).
- `docs/known_issues/README.md` — an index entry.
- `docs/architecture/data-layer.md` (FRED fetch), `docs/architecture/signal-engines.md` (DGR/DPH) —
  updated where they describe the changed behaviour.
- `.claude/review_1184_followup_fixes_walkthrough.md` + `..._task.md`.

## Verification
The targeted tests per agent, then `make ci` (and `make local-ci ARGS="--profile quick"` if time
allows), with the results pasted into the PR.

# Round 3: the shared-field readers and the macro cache (operator-approved 2026-11-18)

Source: the lead's review of the "still open" follow-ups, plus the question carried over from #1185
(does `execution/macro_snapshot.py` read Sahm from a cache that never stores it? Confirmed: yes).

| # | Finding | Owner | Files |
|---|---------|-------|-------|
| R3-1 | `load_cached_macro_dto` requires SAHMREALTIME, which the cache never stores, so it always returns None and the risk gate's macro checks skip on flatten proposals / compose | A (Opus) | `execution/macro_snapshot.py`, `macro_engine.py` (pure `sahm_from_unrate`), `data_engine.py` (series constant) |
| R3-2 | The same loader has no staleness bound (`now` unused), `data_unavailable` or `macro_data_as_of` | A (Opus) | as above |
| R3-3 | MCP `trigger_full_pipeline` step 3 drops Sahm's fallback flag, so it reports a placeholder `Sahm=0.0` as measured and feeds it to the kill switch | B (Sonnet) | `investyo_mcp_server.py` |
| R3-4 | `main_orchestrator._fetch_macro_with_report` reads the racy `last_macro_raw_*` attributes after the fetch, and production_steps falls back to them (`frozenset()` = fail-open) | C (Sonnet) | `main_orchestrator.py`, `pipeline/production_steps.py`, `pipeline/advisory_inputs.py` |
| R3-5 | Round 1/2 leftovers: NaN-truthy `or` chains in processing_engine, `from_raw_dict` None vs NaN, the hash-seed-dependent parity test tolerance; a sweep for other leftovers | D (Sonnet) | `processing_engine.py`, `dto_models.py`, `tests/test_live_queue_scoring_parity_phase1.py` |

Design: Sahm in the cache path is derived from cached UNRATE through ONE pure function that
`macro_engine`'s manual path also uses (no drift between the two, zero network). A cache that exists
but is stale/partial produces `data_unavailable=True` (fails closed); no cache at all stays None.
SAHMREALTIME is not added to `fetch_macro_history()` because that feeds the HMM's feature history.

Documentation: `docs/architecture/execution.md` (macro_snapshot), `signal-engines.md` (Sahm),
`observability-and-apis.md` (MCP), the FRED known-issue write-up (follow-up subsection), plus this
plan, the walkthrough and the task tracker.

Verification: each agent's targeted tests, then `make local-ci` on the final head, pasted into PR #1186
before merging.
