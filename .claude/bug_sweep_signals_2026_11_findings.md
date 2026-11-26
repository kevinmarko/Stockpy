# Bug sweep — `signals/` (T4 rotation slot 4), 2026-11-25

Task T4 of `.claude/cloud_credit_buildout_plan.md`. Scope: every module under `signals/` (27 files): the
registry, the aggregator, `dynamic_weights`, `credibility`, `rank_utils`, `pairs_trading` and each
`SignalModule`. Audited against `docs/BUG_HUNTING_PROCESS.md` §4.E and CLAUDE.md "Performance and
concurrency", plus CONSTRAINT #4 (never fabricate) and CONSTRAINT #6 (fail closed, never crash the
cycle), and the signal-specific checks in the task brief. Next slot in the rotation: `pipeline/`.

## Method

1. Grep pass over all of `signals/` for the mechanical patterns: `async def`, `Retry-After`,
   `max(…min(…))` / `np.clip` clamps, `iterrows`/`apply`, module-level `None` singletons and `global`,
   network calls and timeouts, `.std()` divisions, `fillna(0)`, `score=0.0` returns.
2. Two scratch probes over the live registry (18 registered modules):
   - **Parity probe**: every module that overrides `compute_vectorized` (11 of them) run on a
     400-row frame of every column the modules read, ~35% of cells replaced by NaN/±inf/0/1e-15/
     negatives, compared against its per-row `compute()`. Result: **no mismatch** in RISK ON or
     RECESSION (graham_value's diffs are a probe artifact: its row path reads `context.fundamentals`
     by design, its vectorized path the `graham_number` column).
   - **All-missing probe**: every module fed an all-NaN row. Every one returns `score=0.0` (see O1).
3. Hand review of the aggregator (`aggregate`, `aggregate_vectorized`, weight validation, coverage
   floor), the registry, every `pre_compute`, `dynamic_weights` (IC, Newey-West, multipliers),
   `credibility`, `news_catalyst`'s caches/threads, `pairs_trading`, `rank_utils`.
4. Every candidate was re-checked by hand against the code and its callers. **CONFIRMED** = reproduced
   (failing regression test or scratch probe) with the trigger shown reachable from production code.
   **PLAUSIBLE** = wrong-shaped, but no reachable trigger shown, or the fix needs an operator decision.

Severity uses the SOP §2 tiers: S1 Critical, S2 High, S3 Medium, S4 Low.

## Checks from the brief that passed

| Check | Result |
|-------|--------|
| `SIGNAL_WEIGHTS` keys vs registered modules | Exact match (18/18), no orphan keys; `REGIME_SIGNAL_WEIGHTS` overrides reference only registered names. |
| `is_active_in_regime` and `DISABLED_SIGNAL_MODULES` enforced centrally | Yes, in both `aggregate()` and `aggregate_vectorized()` (and `run_pre_compute` skips disabled modules). No module re-checks them itself. |
| Cross-sectional modules rank in `pre_compute` | Yes: `cross_sectional_momentum`, `multifactor`, `sector_quality_rank`, `lgbm_ranker`, `news_catalyst` all rank/score the universe once; `compute()` only reads the precomputed dict. |
| Missing input → NaN and the aggregator renormalises | The aggregator excludes a non-finite score (contributes 0, warning line) and, **by documented design, does not renormalise** (additive around 50; `signals/aggregator.py` module docstring). Modules themselves return 0.0, not NaN: see O1. |
| No per-row loops in vectorized paths | Only `SignalModule.compute_vectorized`'s documented `df.apply` fallback (already listed in `tests/test_no_iterrows_in_core_engines.py`), the per-ticker `SignalOutput` construction via `zip` in `aggregate_vectorized`, and `pairs_trading`'s position state machine (inherently sequential, not a vectorized path). |
| Degenerate-std guards | `multifactor._zscore_winsorize`, `dynamic_weights` (`naive_t`, `newey_west_t`, `_rank_ic_rows`), `pairs_trading` z-score: all `< 1e-12`. |
| Lookahead in IC | `daily_ic_series` uses only panel dates whose `horizon` has matured by `as_of`; closes after `as_of` are cut. |
| Blocking I/O in `async def`, Retry-After, missing timeouts | No `async def` and no direct HTTP in `signals/` (news/earnings go through `data/`'s throttled clients). |
| Cache expiry | `news_catalyst` caches use `pop(key, None)` under locks; FinBERT lazy init is locked (RLock). |

## Confirmed

| # | Where | Finding | Sev | Evidence | Status |
|---|-------|---------|-----|----------|--------|
| F1 | `signals/lgbm_ranker.py:65` `LGBMRankerSignal.pre_compute` | Keys `context.lgbm_scores` by `universe_df.index`, but `compute()` looks the ticker up by its `Symbol`. Both production callers pass a RangeIndex frame (`pipeline/production_steps.py:3554` passes `ctx.dashboard_df`, built by `processing_engine.compile_dashboard` from a row list and `reset_index`ed by `_drop_benchmark_only_rows`; `pipeline/advisory_inputs.py:1276` builds `pd.DataFrame(rows)`). So every lookup misses and the module scores the neutral 0.5 rank for every ticker even with a deployable model; `build_pit_feature_matrix` (documented "indexed by ticker") also gets integer row labels. Tests only used ticker-indexed frames. | S3 (latent: weight 0 and not deployable today) | Regression test with a RangeIndex universe + `Symbol` column and a deployable stub model: before, the feature matrix and `lgbm_scores` are keyed `[0, 1]` (test fails) so `compute(AAPL)` misses → 0.0; after, keyed by symbol and `compute(AAPL)` → +0.8. | **fixed** (commit "signals: key LGBM ranker scores by Symbol") · `docs/known_issues/lgbm_ranker_signal_range_index_keys_2026_11.md` |
| F2 | `signals/pairs_trading.py:79-92` `generate_pairs_signals` | Lookahead in the warmup prefix. The z-score window length comes from a half-life estimated on the first `half_life_lookback` (63) bars, but z-scores (and so positions) are emitted from bar `zscore_window // 2` onward, i.e. bars that come *before* the end of that prefix use a parameter fitted on later bars. The docstring only claims causality "for t >= warmup"; the existing perturbation tests start their cutoff at 250. Used by the pairs validation adapter (`scripts/refresh_validations.py:4189`) and the on-demand MCP tools (`pairs_ondemand.py`). | S3 | Scratch probe (300-bar cointegrated pair, perturb bars ≥ 40): **36 of 40 pre-cutoff z-scores change**. Not a registered `SignalModule`, so no live score moves. | **fixed** (commit "signals: no pairs z-score inside the warmup prefix") · `docs/known_issues/pairs_warmup_prefix_lookahead_2026_11.md` |

## Confirmed, not fixed: needs an operator decision

| # | Where | Finding | Sev | Why not fixed here |
|---|-------|---------|-----|--------------------|
| O1 | All 18 registered modules (e.g. `timeseries_momentum.py:75`, `cross_sectional_momentum.py:168`, `multifactor.py:244-270`, `sector_quality_rank.py:463`, `rsi2_mean_reversion.py:131`, `graham_value.py`, `dividend_quality.py`, `lgbm_ranker.py:136`) → `pipeline/production_steps.py:3355` `_module_score_rows` | A module with missing input returns `score=0.0` ("Score set to 0 (neutral)"), not NaN. The final score is unaffected (the aggregator does not renormalise, so 0 and an excluded NaN both add 0), but `_module_score_rows` records every finite score, so these placeholders enter the `signal_module_scores_daily` panel as measured scores. `dynamic_weights._rank_ic_rows` then ranks them as a block of ties, which drags the live IC toward 0 (CONSTRAINT #4 in a measurement). | S3 | Probe: true IC 0.276; with 40% of names as 0.0 placeholders **0.210** (−24%); with those names NaN 0.273. Short-history names (no `ROC_12M`), microcaps, names without a cross-sectional rank and unrated fundamentals all hit it in production. `DYNAMIC_SIGNAL_WEIGHTS_MODE` defaults to `shadow`, so no score moves today; under `on` the biased IC would feed weights used by the advisory path (the Robinhood queue). The 0.0 return is documented module-by-module as the chosen contract, and switching to NaN changes the validation replays (`scripts/refresh_validations.py` adapters treat a non-finite score as "no position") and ~20 test files. Options: (a) modules return NaN on missing input (aggregator already handles it; replays need a check); (b) add an explicit "unmeasured" marker to `SignalOutput` (e.g. `confidence == 0.0` is already set by most of these branches) and have `_module_score_rows` skip it; (c) leave and document the dilution. (b) is the smallest change. |

## Plausible: recorded, not fixed

| # | Where | Finding | Sev | Why only plausible |
|---|-------|---------|-----|--------------------|
| P1 | `signals/registry.py:94` `run_pre_compute`, `:139/:171` `compute_all*` | No per-module try/except: one module's `pre_compute` raising aborts every later module's `pre_compute` and the step (`pipeline/production_steps.py:3554` is not wrapped). `compute_all` likewise; only `aggregate_vectorized` has a caller-side fallback. | S3 | Every `pre_compute` guards its own inputs; the only raising input found is P2's. A cheap robustness fix (wrap each module, log, leave its context fields empty) once a trigger is shown. |
| P2 | `signals/multifactor.py:197` | A duplicate `Symbol` in the universe makes `is_microcap.loc[ticker]` a Series and `bool()` raises `ValueError` (probe reproduced); a non-numeric raw input column raises `TypeError` in `.std()`. | S4 | No duplicate-symbol path into `dashboard_df` found (`compile_dashboard` is keyed by tech_raw dict keys). |
| P3 | `signals/multifactor.py:177` | `market_cap.fillna(0.0) < threshold`: a name with an unreported market cap is excluded and labelled "excluded from multifactor scoring (microcap)". Exclusion is honest; the label is not. | S4 | Cosmetic (explanation text); the score is the same 0.0 either way. |
| P4 | `signals/credibility.py:164` | `max(MIN, min(MAX, composite))` lets a NaN composite through as the maximum weight 1.0. Reachable only with NaN `author_followers` (then `_score_authority` returns NaN instead of the 0.5 neutral) or a NaN LLM `confidence`. | S4 | Followers come from source JSON (`int` or `None`); no NaN source found. Gated by `SENTIMENT_INGESTION_ENABLED`. |
| P5 | `signals/aggregator.py:1019` vs `:691` | The vectorized hard gate fires on any active module's `meta_label_proba < META_LABEL_MIN_CONFIDENCE`, including the `SignalOutput` placeholder of a module with no registered labeler; `aggregate()` only hard-gates registered labelers. | S4 | No module sets a placeholder other than 1.0 today, so the paths agree on every reachable input. |
| P6 | `signals/aggregator.py:647` | `aggregate()` calls `module.is_active_in_regime()` unguarded; `_core_groups_applicable` guards the same call. A raising gate aborts that ticker's per-ticker scoring. | S4 | No module's gate raises on a `MacroEconomicDTO`; per-ticker callers catch per ticker. |
| P7 | `signals/lgbm_ranker.py:79-123` | A non-deployable/missing model writes `0.5` (→ score 0.0) for every ticker rather than leaving the dict empty. | S4 | Same O1 contract; the cross-section is constant, so `_rank_ic_rows` already marks those days undefined (no IC bias). |
| P8 | `signals/sentiment_index.py:113-118` `_score_day` | Graduated-degrade rule: with the review term missing it returns `w1 * news`, which is numerically the `w1*news + w2*0` the docstring says it never returns (a missing review is scored as a neutral review); renormalising would be `news` (`w1*news / w1`). | S4 | No production consumer (only its own tests) and `SENTIMENT_INDEX_ENABLED` defaults off. The source methodology uses raw, unnormalised weights (0.4 / 0.1), so renormalising changes the index's scale: an operator choice. At minimum the docstring is wrong. |

## Fix log

- **F1** — `pre_compute` re-indexes by `Symbol` (column kept) before the feature build. Score change on valid
  inputs: deployable model ranking AAPL 0.9 / MSFT 0.1 on a RangeIndex universe, `compute(AAPL)` 0.0 → +0.8,
  `compute(MSFT)` 0.0 → −0.8; the final score is unchanged while the weight is 0.0. Tests:
  `tests/test_lgbm_ranker*.py`, `tests/test_feature_engineering*.py`, `tests/test_signal_registry.py`,
  `tests/test_signal_module_contracts.py` green.
- **F2** — `z_score.iloc[: warmup - 1] = NaN`. Score change on valid inputs: on the probe pair, finite z-scores
  before bar 62 go 43 → 0, positions before bar 62 stay 0, everything from bar 62 on is bit-identical and the
  total return is unchanged (0.0211); a pair that used to open inside the first 62 bars loses that trade. Tests:
  `tests/test_pairs*.py`, `tests/test_validation_pairs*.py`, `tests/test_no_fabricated_metrics.py` green (94).

## Not finished

Nothing from the candidate list is left unchecked. Read only by the probes, not line by line: `edge_garch`,
`sortino_drawdown`, `forecast_alignment`, `dividend_quality`, `relative_strength`, `rsi_extremes`, `aroon_trend`,
`macd_momentum` (vectorized/per-row parity and all-NaN behavior checked; no crash and no mismatch found), and
`dynamic_weights.py` lines 950-1344 (daily refresh and state persistence; skimmed for I/O and atomic writes only).

## Follow-ups (2026-11-25)

- **P1** — fixed by #1431 (registry per-module isolation).
- **P2, P3, P4, P6** — fixed on branch `signals-sweep-leftovers` (each reproduced by a failing
  regression test, `tests/test_signals_sweep_leftovers.py`); write-up
  `docs/known_issues/signals_sweep_leftovers_2026_11.md`. P6 was also present in
  `aggregate_vectorized` (`is_active_in_regime` unguarded there too) and is fixed on both paths.
  Scores on valid inputs bit-identical (fixture sha256 before = after).
- **P3 (scoring), P5, P8** — operator decisions of 2026-11-26, branch `signals-sweep-operator-decisions`
  (`tests/test_signals_sweep_operator_decisions.py`; write-up
  `docs/known_issues/signals_sweep_leftovers_2026_11.md` "Operator decisions" section):
  P3 a no-cap name is now scored on its other factors (Size left out, composite renormalised;
  scores of names WITH a cap bit-identical); P5 the vectorized meta-label hard gate now fires only
  for modules with a registered labeler, matching `aggregate()`; P8 docstring-only, `_score_day`
  returns `w1 * news` = a missing review scored as a neutral review (raw methodology weights kept).
- **P7** — fixed on branch `lgbm-ranker-empty-when-undeployable` (2026-11-26): `lgbm_scores` stays
  empty when nothing was measured and keeps only finite predicted ranks; per-ticker output unchanged.
  Write-up `docs/known_issues/lgbm_ranker_placeholder_scores_2026_11.md`.
