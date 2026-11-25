# Daemon review round 3: walkthrough

Branch `daemon-review-round3-bottlenecks`. Plan: `.claude/daemon_review_round3_implementation_plan.md`.
Root-cause write-up: `docs/known_issues/daemon_strategy_step_network_bottleneck_2026_11.md`.

## What the review found
- **Live log timings** (36 symbols, hourly): cycles took 4.5–9 min, and `StrategyEvalStep` alone took
  180–325 s. Nearly all of that was capped, serial network work: Wikipedia attention, a Yahoo RSS
  429 storm, and the NewsCatalyst headline pass with a per-symbol sleep and uncached FMP earnings
  calls.
- **Feedback-loop audit** (writer → store → reader). These are wired correctly:
  - forecast tracker → naive gate → blend;
  - `pre_compute` before scoring;
  - paper fills → transactions ledger → Kelly (26 of the 30 trades needed so far);
  - HMM regime → sizing multiplier;
  - symbol ratings → universe auto-drop;
  - meta and LGBM model paths;
  - dynamic-weights evidence.
- **Gaps found:**
  - Edge Ratio is NaN at scoring (separate task).
  - `lgbm_ranker` scored with a non-deployable model.
  - 4 features defaulted off.
  - The PIT live snapshots are never read by a trainer.
  - The discovery scan task is disabled, so `scan_candidates.json` dates from 11-02.

## Changes
| # | File(s) | Change |
|---|---------|--------|
| A | `data/attention_sources.py` | Series are cached per UTC day (max age 6 h). The deadline is passed down so a 429 retry that would pass it is skipped. 3 consecutive 429s open a 300 s cooldown. Reset helper: `reset_attention_caches()`. |
| B | `data/sentiment_sources.py` | Yahoo RSS gets one host throttle (0.25 s) and a 300 s cooldown after 3 consecutive 429s. |
| C | `signals/news_catalyst.py` | Earnings rows are cached (6 h, and the cache expires on the ET date change). The 0.12 s sleep is gone. Fetches run on 4 threads; scoring and writes run serially in symbol order, so the output is identical. |
| D | `signals/registry.py`, `pipeline/production_steps.py` | Disabled modules skip `pre_compute`. Their names go into `last_pre_compute_skipped`, and the score panel leaves them out. |
| E | `pipeline/production_steps.py` | `AdvisoryOverlayStep` reuses `ctx.tech_raw` bars when `BARS_BACKFILL_DAYS` equals the advisory window and the cycle is not synthetic. It fetches only the missing symbols and keeps the universe order. |
| F | `execution/fmp_paper_broker.py` | The quote, the stale-quote fallback and `apply_fill` run through `asyncio.to_thread`. Tests moved from `:memory:` to file-backed SQLite. |
| G | `sizing/kelly.py`, `strategy_engine.py` | `warn_once_per_cycle`: the Kelly-disabled warnings log once per sizing cycle, and repeats go to DEBUG. |
| H | `signals/lgbm_ranker.py` | Neutral (no feature build or predict) unless `ml/registry.yaml` marks it deployable. Fails closed. |
| I | `settings.py` (+ regenerated `docs/settings_liveness.json`, `docs/settings_field_census.*`) | **Defaults changed to on:** `FORECAST_SKILL_WEIGHTING_ENABLED`, `FORECAST_MODEL_PERSISTENCE_ENABLED`, `SNEQR_LIVE_QUALITY_FACTS_ENABLED`, `SYMBOL_RATING_AUTO_DROP_ENABLED`. All four were already on in the live `.env` or flags store, so this is a no-op for the daemon. |
| J | `settings.py`, `ml/data/store.py` | `PIT_CAPTURE_ENABLED` is documented as an archive no trainer reads yet. |
| — | `conftest.py` | Per-test `forecasting.model_persistence.MODELS_DIR`. The fetch caches and cooldowns are reset around each test. |

## Code review (`/code-review` high)
The review found 4 issues, all fixed in `0abf34033`:
1. **important:** with persistence on, the model cache leaked across tests. Fixed with a per-test
   `MODELS_DIR`.
2. **important:** skipped modules' neutral outputs would have been written to the signal score
   panel. Now they are excluded.
3. **nit:** a 12 h earnings cache could miss a date announced the same day. Now it is 6 h plus an
   ET-day boundary.
4. **nit:** the attention cache day (ET) didn't match the fetch window (UTC). It is now keyed by
   UTC, with a max age of 6 h.

Also fixed: a pre-existing order dependence in `tests/test_forecast_model_persistence.py`
(`TestCnnLstmCacheConventionStamp`). It failed when run alone on `origin/main`, because the Keras
layer names stay `None` while TF is lazy (#1281).

## Scoring impact
- The `news_catalyst` scores are identical; the test compares 4 workers against 1.
- `lgbm_ranker` (weight 0.10) is now always neutral while non-deployable. Before, it moved scores
  slightly using a model that failed the gate.
- The advisory path now scores on the cycle's own bars, the same frames the paper pipeline used.
- No signal weights or thresholds changed.

## Verification
- **Targeted suites:**
  - Advisory/parity and every file that reads the step: 302 passed, plus 46 for E.
  - Settings-default files: 1290 passed.
  - Attention and sentiment: 178.
  - NewsCatalyst and registry: 285.
  - Broker, Kelly and lgbm: 436, plus 140.
  - After the review fixes: 546 passed and 39 passed, 0 failed.
- `make local-ci`: see the PR.

## Follow-ups (not in this PR)
- Edge Ratio wiring (operator: separate plan and PR).
- Feed the PIT live archive into the training panel.
- Forecasting refit per cycle (about 55–60 s) is worth caching.
- Operator items:
  - re-enable `stockpy-daily-discovery-scan`;
  - drop `reddit` from `.env` `SENTIMENT_SOURCES`;
  - the stray `Stockpy-live/output/runtime_flags.json` is unused.
