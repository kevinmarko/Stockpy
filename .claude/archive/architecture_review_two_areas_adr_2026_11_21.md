# ADR-2026-11-21: Two existing areas to fix next

**Status:** Proposed
**Date:** 2026-11-21
**Deciders:** Operator (both areas sit in the "Everything else" tier: each needs a plan and a PR, and Area 1's live config changes are the operator's call)

## Context

The feature freeze is still on: 26 of 30 closed `main_pipeline` paper trades, a 38% win rate and realized P&L of −$2,684 (`scripts/feature_freeze_status.py`, run 2026-11-21). Five positions are still open (PBF, MPC, DIV, XOM, SHEL), held a median 43 days, with unrealized P&L of −$2,501.

Method: we swept the docs (`docs/known_issues/*`, RUNBOOK, plans, the coverage audit and the module audit) using two Sonnet research agents. We then checked each candidate in the code and against live logs and the DB. Most known-issue docs that read as "Open" turned out to be fixed already. The two areas below are still real today.

---

## Area 1: Paper-pipeline trade quality (scoring rewards extension; losers never exit)

### What's wrong (verified)

1. **The score ranks over-extended names highest.** Score is inversely correlated with result (−0.61 to −0.73; `docs/known_issues/score_rewards_extension_2026_11.md`, status "diagnosed, no code change").
   - **`cross_sectional_momentum`** (weight 15) gives +1 to the top 12-1 month percentile and has no extension term (`signals/cross_sectional_momentum.py:132,179`). The module fails its own gate (PBO 0.867).
   - **`relative_strength`** (weight 10) is a binary ±10 with no magnitude cap (`signals/relative_strength.py:30-34`).
   - **Score saturation.** 5 of 7 entries scoring ≥ 90 had raw scores of 105–127, clamped to 100.
2. **HOLD never exits, and there is no time stop.**
   - Exits fire only on SELL, TRIM, RISK REDUCE or AVOID. RISK REDUCE needs `final_score < 35` (`strategy_engine.py:546-553`).
   - A falling name whose momentum score stays at 35–55 is held indefinitely.
   - `grep max_hold|time_stop` over `execution/`, `pipeline/`, `main_orchestrator.py` and `settings.py` returns nothing.
3. **The new mitigations have not run yet.**
   - The ATR stop, entry and sector caps and HMM calibration went default-on in #1249 (2026-11-21).
   - The daemon restarted Saturday 2026-11-21 13:28, so no weekday cycle has run them yet.
   - `evaluate_atr_stops` covers pre-existing longs too, falling back to dashboard ATR (`execution/paper_entry_rules.py:459-520`). PBF (−20.5%), MPC (−21.6%) and SHEL (−11.8%) should be tested on Monday.
   - The live `.env` overrides `PAPER_PIPELINE_MAX_RUNUP_20D=0` and `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0`.

### Options

| | A: Config only (disable `cross_sectional_momentum`, or `DYNAMIC_SIGNAL_WEIGHTS_MODE=on`) | B: Score de-saturation in existing modules | C: Time/underwater exit for stale HOLDs |
|---|---|---|---|
| Complexity | Low (no code) | Medium | Medium |
| Evidence | In-sample, ~2 months, 23 trades | Replay can validate (`validation/paper_rules_replay.py`) | Replay cannot fully validate |
| Freeze tier | Operator's call | Enhancement (allowed) | Enhancement to the exit rules (allowed) |
| Risk | Shifts the whole score; the module also feeds other strategies | Scoring change needs `strategy-validation` | New exit can churn; interacts with the ATR stop |

**Option B in detail:** make `relative_strength` scale with magnitude, and add an extension penalty or clamp before the 100 cap. Files: `signals/relative_strength.py`, `signals/cross_sectional_momentum.py`, `docs/signals/*.md`.

**Option C in detail:** close a position that is underwater and held longer than N days with no signal change. Files: `execution/paper_entry_rules.py`, `main_orchestrator.py:~1415`, `settings.py`.

### Decision (proposed)

1. **Phase 0, Monday 2026-11-23, no code.** Confirm the ATR stop evaluates and fires on the five open positions. Grep `~/.stockpy_local/logs/investyo.log` for `ATR stop`, and check `paper_closed_trades` for `stop_atr` closes. If it is skipped (`not_in_dashboard`, `atr_unavailable`), that is a bug fix to make first.
2. **Phase 1 (PR `score-module-ablation-replay`).** A 20-year point-in-time ablation replay of the composite without, or with half of, `cross_sectional_momentum` (and `relative_strength`). Then apply a pre-registered decision rule.

   *Correction, 2026-11-21:* this replaces the first draft, "Option B: extension-aware de-saturation". The repo's own evidence ruled that out:
   - `score_rewards_extension_2026_11.md` §3 showed that no in-sample extension penalty beats removing the modules.
   - #1255 already measures `Score_Uncapped`.
   - Dynamic IC weighting (#1261/#1262) validated as no better or worse than static.

   The plan is `.claude/score_module_ablation_replay_implementation_plan.md`.
3. **Phase 2 (PR, only if Phase 0 shows the ATR stop leaves stale losers).** Option C: an underwater time stop.
4. **Option A** is offered to the operator as an immediate stopgap. We don't do it by default.

**Tests:** `tests/test_paper_entry_rules.py`, `tests/test_execute_broker_orders.py`, `tests/test_disabled_signal_modules.py` and a new `tests/test_relative_strength_signal.py` (no dedicated test exists today), with a lookahead perturbation test.
**Docs:** `docs/signals/relative_strength.md`, `docs/signals/cross_sectional_momentum.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md`, the two known-issue docs. Also fix the status line of `paper_pipeline_losses_regime_flip_entries_2026_11.md`: it says both "on by default" and "All flags default off".

---

## Area 2: Sentiment sources swallow failures (dead circuit breaker; 429s read as "no news")

### What's wrong (verified)

- **Failures are swallowed.** `YahooRSSSource.fetch` catches every exception, logs a warning and returns `[]` (`data/sentiment_sources.py:393-418`). The FMP news, Google News RSS, StockTwits and EDGAR sources do the same (per the agent's sweep: ~:379, :1133, :1285, :1413).
- **So the breaker never trips.** `CompositeSentimentSource` counts failures, and trips `SENTIMENT_CIRCUIT_BREAKER_THRESHOLD`, only inside its own `except` (`:1831-1847`). These sources never raise, so it can never trip.
- **Live evidence.** `~/Stockpy-live/output/stack_daemon.log` holds **61,589** `YahooRSSSource.fetch(...) 429` warnings. They were still occurring at 2026-11-21 13:00. Wikipedia pageviews add ~1.2k more.
- **Impact.**
  - It breaks CONSTRAINT #4 (never fabricate) in spirit: a rate-limited feed reports "zero headlines", not "unavailable".
  - The sentiment and news-catalyst input is silently thin every cycle.
  - One 429 storm turns into thousands of wasted calls.
  - It also bloats an unrotated 482 MB log.

### Options

| | A: Sources raise a typed `SourceUnavailable`; the composite counts it | B: Sources return `(docs, status)` | C: Add a per-source 429 cooldown only |
|---|---|---|---|
| Complexity | Low–Med | Med (signature change across callers) | Low |
| Fixes honesty | Yes | Yes | No |
| Fixes call storm | Yes, with the breaker | Yes | Yes |
| Blast radius | Composite plus direct callers of `.fetch` | Every caller | One module |

### Decision (proposed)

Choose **A + C**:

1. Each source re-raises network and HTTP errors as `SourceUnavailable`, but still returns `[]` for a genuine empty feed.
2. `CompositeSentimentSource` already handles the exception path.
3. Add a per-process 429 cooldown for Yahoo and Wikipedia, mirroring GDELT (`data/sentiment_sources.py:504-626`). It reuses the module's shared throttle, per the one-limiter-per-host rule.
4. Expose a per-cycle `unavailable_sources` list so downstream sentiment reads "unavailable", not 0.
5. First audit the direct callers of `.fetch()` outside the composite, so none of them crashes the cycle (CONSTRAINT #6).

**Tests:** `tests/test_sentiment_sources.py`, plus breaker-trip and cooldown tests modelled on `tests/test_gdelt_rate_limiter.py`.
**Docs:** a new `docs/known_issues/sentiment_sources_swallowed_429_dead_breaker_2026_11.md` with an entry in its README, and `docs/architecture/data-layer.md`.
**Small add-on:** rotate `output/stack_daemon.log` (`scripts/investyo_stack_service.sh:141` appends with `>>` forever).

---

## Considered and deferred

- **Forecast ledger: 1.34M matured rows were never scored.** The live `forecast_errors` table has 53% null `actual_price` across 990 symbols, against 36 symbols in today's universe. That makes the skill stats survivor-biased. It has high strategic value for the forecasting rebuild (F3/F5), but it is gated on an operator backfill decision (`scripts/score_pending_forecasts.py --write`). It is the next candidate after these two.
- **Daemon interval reset on an unchanged `set_interval`** (`desktop/daemon_runtime.py:820`). It is real but dormant: the interval key is not in the runtime-flags store today. It is a small fix to fold into any daemon PR.

## Consequences

- **Easier:** the remaining 4 trades toward the freeze minimum reflect a score that doesn't chase extension and exits that cut losers. The sentiment input becomes honest about its gaps.
- **Harder:** scoring changes shift live paper behavior on `git pull`, because features ship on. The PR must list the changed defaults.
- **Revisit:** recheck the score-vs-result correlation once 50 trades have closed. Phase 2 (the time stop) depends on what the ATR stop does on Monday.

## Action items

1. [ ] Mon 2026-11-23, after the first in-hours cycle: verify ATR stop evaluation and closes (Area 1, Phase 0)
2. [ ] Area 2 PR: `SourceUnavailable` + 429 cooldown + `unavailable_sources` + tests + docs (branch `sentiment-source-failure-honesty`)
3. [x] Area 1 Phase 1: module-ablation replay (#1270; run 2026-11-21 on #1271's fast schedule). Result: removing `cross_sectional_momentum` is significantly worse over 20 years (−0.84%/yr, CI [−1.62%, −0.04%]), so the weights stay and the Option A stopgap is not recommended
4. [ ] Operator decision: Option A stopgap (disable `cross_sectional_momentum` / dynamic weights `on`), yes or no
5. [ ] Area 1 Phase 2, only if needed after step 1: underwater time stop
