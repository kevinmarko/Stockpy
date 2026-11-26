# Signals sweep operator decisions: implementation plan (2026-11-26)

Operator decisions on `.claude/bug_sweep_signals_2026_11_findings.md` P3, P5, P8. Branch `signals-sweep-operator-decisions`.

1. **Multifactor, no market cap** (`signals/multifactor.py`). Split `_zscore_winsorize` into `_zscore_stats` + `_apply_zscore` (same arithmetic). `pre_compute` takes the z-score statistics from the known-cap, non-microcap population only and applies them to the no-cap names for Value/Quality/LowVol; `Size_Z` is NaN for them; composite = mean over available factors. `compute()` drops the unknown-cap neutral branch and appends "size factor unavailable". Microcaps with a known cap stay excluded. Names with a cap stay bit-identical (proven by hash).
2. **P5** (`signals/aggregator.py::aggregate_vectorized`). Hard gate over only the columns of modules with a registered labeler, as in `aggregate()`.
3. **P8** (`signals/sentiment_index.py` module docstring). Docstring only.

Tests: `tests/test_signals_sweep_operator_decisions.py` (new); update the three older tests that pinned the old unknown-cap exclusion.

Documentation step: `docs/signals/multifactor.md` (logic, failure modes, Backtest Validation note: replay panel can change, `multifactor_lowvol_size` cannot; no validation run), `docs/known_issues/signals_sweep_leftovers_2026_11.md`, the findings follow-ups. `CLAUDE.md`/`AGENTS.md` unchanged (no rule or command changed).
