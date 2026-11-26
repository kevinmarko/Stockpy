# Daemon review round 3 — cycle bottlenecks + model wiring

## Context
Third daemon review, after #1275/#1276/#1281/#1282 (those fixed `desktop/daemon_runtime.py`). This round
covers the per-cycle pipeline and whether its outputs reach the models and the advisory path.
Live logs (36 symbols, hourly) give a cycle time of **4.5–9 min**. **StrategyEvalStep alone takes
3–5 min**, and nearly all of that is serial network work inside signal `pre_compute`:
- Wikipedia attention: 60–107 s. It overruns its 60 s cap and refetches daily data every hour.
- Yahoo RSS sentiment: about 50 s of repeated HTTP 429s with no cooldown.
- NewsCatalyst headline pass: about 44 s. It is serial, sleeps 0.12 s per symbol and refetches FMP
  earnings each time.

A second agent mapped the feedback loops from writer to reader. The forecast tracker, pre_compute,
paper fills → Kelly, the HMM regime → sizing, and the symbol ratings are all wired. Gaps it found:
- Edge Ratio is NaN at scoring (separate task, per the operator).
- `lgbm_ranker` scores with a non-deployable model.
- 4 features default off.
- PIT snapshots are written but no trainer reads them.

Outcome: cut StrategyEvalStep by about 2–3 min per cycle with no change to the scores. Fix the
small wiring gaps.
Branch `daemon-review-round3-bottlenecks`. PR artifacts go in `.claude/daemon_review_round3_*`.

## Changes

### A. Attention fetch — `data/attention_sources.py`
- Cache each article's daily series in memory, keyed by (title, lookback) and one US/Eastern day,
  locked, purged when the day rolls. A cache hit makes no request. Pageviews only change once a day,
  so the scores are identical.
- `compute_attention_scores_for_universe` passes its deadline down. `fetch_daily_series` skips a 429
  retry when the wait would pass the deadline.
- Add a module-level 429 cooldown on the GDELT pattern (`data/sentiment_sources.py:506-606`): after N
  consecutive 429s, skip Wikimedia for a few minutes. Failed and skipped symbols get NaN, never a
  fabricated value.
- Tests: `tests/test_attention_sources.py` (cache hit makes no request, deadline-aware retry,
  cooldown).

### B. Yahoo RSS throttle and cooldown — `data/sentiment_sources.py::YahooRSSSource.fetch`
- One module-level throttle for the host, plus a cooldown after 3 consecutive 429s. While the
  cooldown is open, `fetch` returns `[]` with one log line. This follows the CLAUDE.md
  shared-limiter-per-host rule.
- Tests: `tests/test_sentiment_sources.py`, following the pattern of `tests/test_gdelt_rate_limiter.py`.

### C. NewsCatalyst headline pass — `signals/news_catalyst.py` (pre_compute loop, about :974)
- Cache `fetch_earnings_rows` per symbol in memory with a 12 h TTL, keeping the
  `fetch_next_earnings_any` contract.
- Drop `time.sleep(0.12)`; the FMP limiter in `data/fmp_client.py` already paces calls.
- Fetch earnings and headlines on a 4-worker `ThreadPoolExecutor`, then score them serially in
  symbol order, so FinBERT is never shared across threads and the output stays deterministic.
  Per-symbol try/except is kept.
- Tests: `tests/test_news_catalyst.py` (same scores as the serial path, earnings cache hit).

### D. Registry skips disabled modules — `signals/registry.py::run_pre_compute`
- Skip `pre_compute` for modules in `settings.DISABLED_SIGNAL_MODULES`, the same set the aggregator
  drops. Today a disabled `news_catalyst` still costs about 96 s per cycle.
- Tests: `tests/test_signal_registry.py`.

### E. AdvisoryOverlayStep reuses the cycle's bars — `pipeline/production_steps.py:4012`
- Seed `bars_dict` from `ctx.tech_raw`, the same window fetched by AsyncDataFetchStep, and fetch only
  the missing symbols through `fetch_bars_for_universe`. Paper and the live queue then score on the
  same bars, which helps the parity plan.
- Tests: `tests/test_live_queue_scoring_parity_phase1.py`,
  `tests/test_daemon_advisory_shadow_equivalence.py`, plus a new test that a symbol in tech_raw
  triggers no fetch.

### F. Paper broker blocking I/O — `execution/fmp_paper_broker.py:246, :361`
- Wrap the quote fetch (and its fallback) and `store.apply_fill` in `asyncio.to_thread`, matching the
  other methods at :504-516. This applies the no-blocking-I/O-in-async rule.
- Tests: `tests/test_fmp_paper_broker.py`.

### G. Kelly warning once per cycle — `sizing/kelly.py`, `strategy_engine.py`
- Inside `sizing_cycle_cache()`, log the "Kelly disabled (n<30)" warnings once per cycle instead of
  36×2. Outside the cache, behavior is unchanged.
- Tests: `tests/test_kelly*.py` / `tests/test_position_sizer.py`.

### H. lgbm_ranker goes neutral when not deployable — `signals/lgbm_ranker.py`
- `pre_compute` reads the `ml/registry.yaml` deployable flag. If the model is non-deployable it is
  neutral (score 0), which matches the module docstring and skips the per-cycle feature build and
  predict. Current impact is weight 0.10 out of about 300, so a negligible score change. Stated in
  the PR.
- Tests: `tests/test_lgbm_ranker*.py`.

### I. Defaults ship on (operator approved) — `settings.py`
- Flip four defaults from off to on: `FORECAST_SKILL_WEIGHTING_ENABLED`,
  `FORECAST_MODEL_PERSISTENCE_ENABLED`, `SNEQR_LIVE_QUALITY_FACTS_ENABLED`,
  `SYMBOL_RATING_AUTO_DROP_ENABLED`.
- No-op for the live daemon, which already has them on. The PR lists the changed defaults.
- Regenerate `docs/settings_liveness.json` and `docs/settings_field_census.*` with their `--write`
  scripts, and fix any tests that pinned the old defaults.

### J. Docs only
- `PIT_CAPTURE_ENABLED` description: say the live snapshots are an archive that the training panel
  does not read yet.
- Correct the docstring in `ml/data/store.py`.

## Not in this PR
- **Edge Ratio wiring:** the operator chose a separate plan and PR. I'll propose it as a new task
  card.
- **`RISK_GATE_VALIDATION_OWNER_ENABLED`:** stays off, per the operator.
- **PIT snapshots → training panel:** a follow-up task.
- **Operator items, reported only:**
  - The `stockpy-daily-discovery-scan` task is disabled, so `scan_candidates.json` dates from 11-02.
  - `.env` `SENTIMENT_SOURCES` still lists `reddit`.
  - A stray `/Users/kevinlee/Stockpy-live/output/runtime_flags.json` is never read.
  - Attention_Score is display-only.
- **Small items skipped:**
  - Moving the kill-switch check earlier.
  - The forecast-tracker `bars=` reuse, about 0.3 s.
  - Engine construction per call, about 6 ms each.

## Docs
- `docs/architecture/signal-engines.md` (registry skip, news pass).
- `docs/architecture/data-layer.md` (attention cache, Yahoo cooldown).
- `docs/architecture/execution.md` (broker to_thread).
- A new `docs/known_issues/daemon_strategy_step_network_bottleneck_2026_11.md`.
- `.claude/daemon_review_round3_{implementation_plan,task,walkthrough}.md`.

## Verification
- After each edit, run the targeted test files named above. They must show 0 failures.
- **`/code-review` of the whole branch diff** (operator request), after implementation and the
  targeted tests. Fix every confirmed finding, re-run the affected tests, and list the findings and
  their outcomes in the PR.
- `make local-ci`, run alone (16 GB Mac). Paste the table into the PR.
- A dry-run timing check: `python3 main_orchestrator.py` (dry-run) or `make verify`, comparing the
  strategy step's "finished in" time against today's 180–320 s, where the network allows.
- After merge, read the live daemon log's step timings from the next hourly cycle once
  `launchctl kickstart -k` restarts the stack. That restart is the operator's call; I'll offer it.
