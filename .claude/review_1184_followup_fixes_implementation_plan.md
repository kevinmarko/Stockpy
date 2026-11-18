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
