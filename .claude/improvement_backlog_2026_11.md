# Improvement backlog, 2026-11 (cloud-credit ideas wave)

Research only, no code changed. Written 2026-11-25 on `improvement-backlog-2026-11` at `2ff661929`.
Scope rule: CLAUDE.md "Development focus: improve what exists". An item that would add a wholly new
signal module, strategy, Pilot, screen, data source or ML model is marked **NEW: needs operator OK**.
Everything else is an enhancement to something that already exists.

## How the evidence was gathered

- **Daemon logs** (read only): `~/.stockpy_local/logs/investyo.log`, which covers 2026-11-21 13:46 →
  2026-11-25 15:28 ET (about four sessions). It holds 5,783 WARNING/ERROR/CRITICAL lines and 17 ERROR
  lines. To get signatures I removed the timestamp and replaced numbers, `(TICKER)` and `[...]` with
  placeholders. The older rotations (`investyo.log.1`–`.5`, back to 2026-10-23) were used only to
  check whether a signature is new. Top signatures for the current window:

  | # | Count | Signature (normalized) |
  |---|------:|------------------------|
  | 1 | 1,454 | `data.sentiment_sources` CompositeSentimentSource: per-cycle document budget (2000) reached; skipping lower-priority source (e.g. `edgar`) |
  | 2 | 827 | `EvaluationEngine` Portfolio heat unmeasured this cycle (NaN; **account equity unknown**) |
  | 3 | 188 | GDELTSource.fetch window failed: HTTPSConnectionPool read timeout |
  | 4 | 187 | `QuantTelemetry` Entry price N not measurable against these bars (`fill_outside_entry_bar`): MFE/MAE left NaN |
  | 5 | 186 | YahooRSSSource.fetch failed: 429 Too Many Requests |
  | 6 | 163 | GDELT cooldown active after N consecutive failed requests |
  | 7 | 149 | `sizing.kelly` aggregate Kelly: only N model trades since `KELLY_SAMPLE_START_DATE` (< N required) |
  | 8 | 118 | `strategy_engine` Kelly sizing disabled (aggregate_kelly_insufficient) |
  | 9 | 108 | `strategy_engine` Kelly sizing fallback: realized_vol unavailable/non-positive; sizing weight = 0.0 |
  | 10 | 77 | `google_trends_client` cooldown threshold reached |
  | 11 | 66 + 66 | `ML.MetaBootstrap` meta-labeler for `timeseries_momentum` / `cross_sectional_momentum` on disk but NOT deployable (cpcv_dsr≈2e-48) |
  | 12 | 64 | `DTO_Validator` Open/Close outside High-Low; normalizing (all for `ET`) |
  | 13 | 58 | `data.attention_sources` circuit breaker tripped after 3 no-score outcomes |
  | 14 | 57 | `trend_indicators` insufficient data points for indicator calculations |
  | 15 | 57 | Yahoo RSS returned HTTP 429 N times in a row; skipping Yahoo RSS |
  | 16 | 55 | Wikimedia cooldown active after N consecutive HTTP 404 fetches |
  | 17 | 52 | CompositeProvider: bars provider fmp raised for `ET` (empty/malformed intraday payload) |
  | 18 | 47 | FMPProvider.get_fundamentals: N/N numeric fields NaN (degraded response) |
  | 19 | 46 | GDELTSource abandoning remaining windows after HTTP 429 |
  | 20 | 46 | orchestrator_daemon received signal, tearing down (restarts; 31 in `.log.1`) |
  | (21) | 42 | Universe: `scan_candidates.json` is 20 days old (threshold 7) |
  | ERR | 17 | `execution.order_manager` paper order rejected, stale quote (8× `sell CRAC`, quote 13,401–18,786 s old; NTDOY buys at 902–993 s vs a 900 s max) |

  `load_env_watchlist: rejected implausible ticker(s) ['# PLAIN TEXT …']` occurs 1,646 times in the
  older rotations and 0 times in the current window. It is fixed or no longer triggers, so it is not
  listed as an item.
- **Forecasting telemetry.** The `Forecasting phases` INFO line (37 occurrences) for 82 symbols on
  8 workers on 2026-11-25 reads: step wall 39–47 s; summed over workers total 312–371 s, of which
  `tracker_read` 144–178 s, `tracker_write` 91–121 s and `tracker_lock_wait` 187–241 s (810–884
  contended acquisitions). `cnn_lstm` takes 44–54 s and the model fits 11–14 s. The forecast-tracker
  SQLite access, not the models, is the largest share of forecasting time.
- **Docs.** I read the six `.claude/bug_sweep_*_2026_11_findings.md` files (their PLAUSIBLE,
  "confirmed, not fixed" and Operator rows), `docs/known_issues/README.md`, `docs/experiments/*`,
  the Backtest Validation sections of `docs/signals/*.md`, the tail of
  `docs/VALIDATION_STRATEGY_FIX_LOG.md`, the `docs/RUNBOOK.md` §3 index and
  `docs/test_coverage_analysis.md`.
- **Webapp.** `webapp/src/screens` has 58 screen files. Five have no co-located `*.test.tsx`:
  `RetrospectiveJournal.tsx` (997 lines), `SettingsBrokers.tsx` (306), `PaperOutcomesPanel.tsx`
  (286), `PilotsManager.tsx` (31) and `SettingsUniverse.tsx` (27). `RetrospectiveJournal` has a
  partial sibling test, `RetrospectiveJournalModelFeed.test.tsx`.

Nothing below claims a measured speedup or a coverage number beyond the counts above.

Legend: **Effort** S (< ½ day) / M (1–2 days) / L (> 2 days). **Money** = touches real money or live
execution (yes → operator item, not for a headless agent). **Kind** = Enhancement or NEW.

---

## A. Accuracy

**A1. Find out why `_paper_account_equity()` returns None on every cycle, so the paper heat limit
actually applies.**
What and why: the log has 827 "Portfolio heat unmeasured (NaN; account equity unknown)" lines over
four days, which is every cycle. `pipeline/production_steps.py:4162-4166` passes
`account_equity=_paper_account_equity()` (`:841`) into `EvaluationEngine.evaluate_portfolio`, and
`evaluation_engine.py:972-980` then skips the heat-limit halt on paper. The halt fails *open* on paper
because the denominator is never known. Likely causes: one NaN-marked position makes the total
non-finite, or the ledger read fails. Diagnose first, then fix the read.
Payoff: high. The heat limit is the only book-level brake on paper.
Effort: S–M. Risk: low–medium (paper entries can be halted once heat is measured).
Money: no (paper ledger). Before changing it, confirm that the `Action_Signal` the halt rewrites does
not reach `AgenticQueueStep`; the queue reads advisory `Recommendation`s, not `dashboard_df`.
Kind: Enhancement (bug fix).

**A2. Placeholder `score=0.0` from modules with missing input must not enter the IC panel.**
What and why: signals sweep O1. All 18 modules return `score=0.0` when their input is missing.
`production_steps.py:3355` `_module_score_rows` records them in `signal_module_scores_daily` as
measured scores, and `dynamic_weights._rank_ic_rows` ranks them. This skews the dynamic weights,
which have been on since 2026-11-21 (RUNBOOK §3.20).
Proposed fix: have `_module_score_rows` skip rows whose `SignalOutput` marks the input as missing
(for example an `insufficient_data` flag or a reason string). The module contracts stay unchanged.
Payoff: high (dynamic weights are learned from this panel). Effort: M. Risk: low.
Money: indirect. `SIGNAL_WEIGHTS` and the dynamic weights feed `StrategyEngine`, and the advisory
path reads them too. Fixing panel hygiene changes which weights are learned, so the PR should
disclose it. Kind: Enhancement.

**A3. LGBM ranker writes a 0.5 placeholder when its model is not deployable.**
What and why: signals sweep P7 (`signals/lgbm_ranker.py:79-123`). Same family as A2: leave the dict
empty or NaN. Fold it into A2. Payoff: medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**A4. The vectorized hard gate fires on placeholder `meta_label_proba`.**
What and why: signals sweep P5 (`signals/aggregator.py:1019` vs `:691`). `aggregate_vectorized`
hard-gates on any active module's `meta_label_proba`, including modules with no registered labeler.
Per-ticker `aggregate()` does not, so the two paths disagree. Today the log shows both momentum
labelers unregistered (66+66 "NOT deployable"), so they are treated as P=1.0 and the gate is benign.
It bites as soon as one is registered.
Payoff: medium (path parity). Effort: S. Risk: medium (changes gating once a labeler is deployed).
Money: indirect (StrategyEngine). Kind: Enhancement.

**A5. Momentum meta-labelers: retrain or delete the dead artifacts.**
What and why: `ml/meta_bootstrap.py:301` warns 132× in four days that `timeseries_momentum` and
`cross_sectional_momentum` labelers exist on disk with `cpcv_dsr=1.98e-48`. Either rerun
`scripts/train_meta_labelers.py` with the current data and record an honest result, or archive the
non-deployable `.pkl`s so the bootstrap is quiet.
Payoff: medium (log noise; a labeler that passes would sharpen momentum entries). Effort: M.
Risk: low. Money: no. Kind: Enhancement (retraining an existing model is not a new model).

**A6. MFE/MAE NaN for fills outside the entry bar (adjusted bars vs raw fill).**
What and why: 187× `fill_outside_entry_bar` (`evaluation_engine.py:207`). Every paper trade after a
split or dividend adjustment loses its excursion stats, and the paper track-record diagnostics
(RUNBOOK §3.16) use MFE/MAE. Fix: rescale the raw fill by the bar store's adjustment factor for that
date (already available: `docs/known_issues/bar_store_adjustment_drift_and_staleness_2026_11.md`),
or measure excursions against unadjusted bars.
Payoff: medium–high for trade-quality research. Effort: M. Risk: low. Money: no. Kind: Enhancement.

**A7. Sizing fallback says "weight = 0.0" when realized vol is unavailable.**
What and why: 108× at `strategy_engine.py:979`. Kelly is still disabled by sample size (149+118
lines; the 2026-11-24 track record is 31 closed trades and Kelly needs more since
`KELLY_SAMPLE_START_DATE`), so cold-start vol-target sizing is the real path. When that path also
lacks realized vol the name gets 0.0. That is honest, but nothing counts how often it happens or why
(short history? `trend_indicators` "insufficient data" 57×). Add a per-cycle count with reasons to
the cycle telemetry, and check whether the vol source should fall back to the GARCH sigma the
forecaster already fits.
Payoff: medium. Effort: S (count) / M (fallback). Risk: low.
Money: the advisory path has its own sizing, so no. Kind: Enhancement.

**A8. `multifactor` labels a missing market cap as "microcap".**
What and why: signals sweep P3 (`signals/multifactor.py:177`, `fillna(0.0) < threshold`). Excluding
the name is correct; the explanation text is fabricated. Say "market cap unavailable".
Payoff: low (explanation honesty, CONSTRAINT #4). Effort: S. Risk: none. Money: no. Kind: Enhancement.

**A9. `sentiment_index._score_day` scores a missing review term as neutral.**
What and why: signals sweep P8 (`signals/sentiment_index.py:113-118`). This violates the
graduated-degrade rule. Renormalize over the components that are present
(`docs/known_issues/graduated_degrade_all_or_nothing_blends.md`).
Payoff: low–medium. Effort: S. Risk: low (shifts sentiment scores). Money: indirect. Kind: Enhancement.

**A10. A blank EDGAR 8-K description is archived with a lexicon score.**
What and why: data sweep P5 (`data/sentiment_sources.py:1765`). It enters the sentiment aggregate at
institutional weight with a fabricated ~0.0 score. Skip it or store it as unscored.
Payoff: low–medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**A11. A partial FMP grades payload scores missing counts as 0; debt-to-equity can silently use total
liabilities.**
What and why: data sweep P15 (`data/fmp_feeds_company.py:94-97`, `data/yahoo_fundamentals.py:282`).
Return NaN for a partial payload and label the fallback.
Payoff: low–medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**A12. Drawdown control for the momentum family that fails the MaxDD gate.**
What and why: `cross_sectional_momentum` (MaxDD 37%), `relative_strength` (46%), `edge_garch` (34%)
and `multifactor` fail only the MaxDD < 30% gate (`docs/signals/*.md` Backtest Validation). The ablation
of 2026-11-21 (`VALIDATION_STRATEGY_FIX_LOG.md:3614`) showed that removing either momentum module
makes the composite significantly worse, so the modules matter. A pre-registered variant with a
vol-scaled or crash-protected exposure (the dynamic momentum scaling idea) of the *existing*
modules, validated through the harness with the trial count disclosed, is an enhancement and does
not add a new module.
Payoff: potentially high (a deployable momentum leg). Effort: L. Risk: medium (multiple-testing
inflation; count trials honestly). Money: no (validation only). Kind: Enhancement (a variant of an
existing strategy).

## B. Robustness

**B1. One module's `pre_compute` exception aborts the rest.**
What and why: signals sweep P1 (`signals/registry.py:94` `run_pre_compute`, `:139/:171`
`compute_all*`; caller `production_steps.py:3554` not wrapped). Wrap each module, dead-letter it,
leave its context empty and log it (CONSTRAINT #6).
Payoff: high (one bad module currently costs the whole StrategyEval step). Effort: S. Risk: low.
Money: no. Kind: Enhancement.

**B2. Async steps have no step-level timeout.**
What and why: pipeline sweep P1 (`pipeline/runner.py` async branch). `BrokerExecutionStep` and
`AsyncDataFetchStep` are unbounded, and so is the daemon's `run_until_complete`. The 2026-11-23 and
2026-11-25 shutdown logs show "timeout elapsed while a run was still in flight". Bound async steps by
`PIPELINE_STEP_TIMEOUT_SECONDS` through `asyncio.wait_for` with a stop event, as `RuleShadowStep`
does. Note that `BrokerExecutionStep` is paper-only by construction.
Payoff: high. Effort: M. Risk: medium (a cancelled broker step mid-order; the coid idempotency and
`should_persist` already guard it). Money: no (FMP paper only; never runs when live). Kind: Enhancement.

**B3. Forward-test and module sleeves time out without a stop event.**
What and why: pipeline sweep P2. `StrategyForwardTestStep` and `ModuleSleeveStep` use
`asyncio.wait_for` but no `stop` event, so an in-flight `to_thread` can keep writing after the
timeout. #1401 made the forward-test sleeves check abandonment. Extend the same pattern to the
module sleeves.
Payoff: medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**B4. Insider feed stamps "fetched" on an outage.** — *Done 2026-11-25 (branch `insider-stamp-and-sector-write-gate`).*
What and why: pipeline sweep P5. `fetch_insider_stats` returns `[]` on failure, `mark_insider_fetched`
still runs, and retries are then suppressed for 7 days. Same class as the #1406 analyst fix: stamp
only on a real response.
Payoff: medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**B5. `is_held=False` recorded when the Robinhood snapshot is unknown.** — *Done 2026-11-25 (branch `symbol-rating-is-held-unknown`).*
What and why: pipeline sweep P6 (`_record_symbol_ratings`). The rating store records a fabricated
"not held" that feeds auto-drops. Record None.
Payoff: medium (auto-drop could remove a held name from the universe). Effort: S. Risk: low.
Money: read-only of Robinhood state; it touches no orders. Kind: Enhancement.

**B6. Sector-selection correlation write ignores `should_persist`.** — *Done 2026-11-25 (branch `insider-stamp-and-sector-write-gate`).*
What and why: pipeline sweep P7 (`_apply_sector_selection` → `record_correlations`). It is the only
durable write in `StrategyEvalStep` with no synthetic/abandon gate.
Payoff: low–medium. Effort: S. Risk: none. Money: no. Kind: Enhancement.

**B7. FMP quotes accept `price <= 0` / NaN and stop the fallback chain.** — *Done: fixed by #1410, pinned by #1427; yfinance follow-up 2026-11-25 (branch `fmp-quote-reject-bad-price`, `docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md`).*
What and why: data sweep P3 (`data/market_data.py:1100-1112, 1196-1213`). `get_latest_trade` already
rejects these. Reject them in quotes too, so yfinance gets a turn and the composite never caches a
bad price.
Payoff: medium. Effort: S. Risk: low. Money: indirect (quotes feed everything). This is a data-layer
honesty fix, but the PR should say it. Kind: Enhancement.

**B8. Paper store: NaN fill prices pass `price <= 0.0` checks; `max(0.0, nan)` settles options as
worthless.**
What and why: data sweep P4 (`data/paper_account_store.py:1706-1708, 1968-1969, 2925-2941`). Use
`math.isfinite`. This is the "NaN never passes a clamp" rule.
Payoff: medium (a NaN cash balance would corrupt the paper account). Effort: S. Risk: low. Money: no.
Kind: Enhancement.

**B9. RAG index: rows are marked indexed before a non-atomic `faiss.write_index`.**
What and why: data sweep P7 (`data/rag_index.py:240-249, 327-333`). Write to a temp file, then
`os.replace`, then mark the rows.
Payoff: low–medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**B10. Liquidity tier: a NaN market cap reads as "illiquid".**
What and why: execution sweep P2 (`execution/cost_model.py:49`). Paper costs are inflated about 3×
(probe: $1.50 vs $0.55 on 10×$100). Map NaN to a disclosed default tier, or "unknown" with the
median tier's cost.
Payoff: medium (paper P&L realism, sleeve comparisons). Effort: S. Risk: low.
Money: no (paper cost model; the harness also uses `TieredCostModel`, so disclose that backtest costs
shift). Kind: Enhancement.

**B11. Sizing settings accept NaN, inf and negative values.**
What and why: sizing sweep P8 / O1. Operator item (see the Operator items section).

## C. Speed

**C1. Forecast-tracker SQLite contention dominates forecasting time.**
**Status: done in code (2026-11-28, branch `forecast-tracker-bulk-io`): ledger phases around the pool, multi-symbol reads, one flush. Local synthetic measurement and the live-log lines to check: `docs/known_issues/forecast_tracker_lock_contention_2026_11.md`. Live gain not yet measured.**
What and why: measured in `Forecasting phases` (2026-11-25): `tracker_lock_wait` 187–241 s,
`tracker_read` 144–178 s and `tracker_write` 91–121 s out of 312–371 s of summed worker time, across
810–884 contended lock acquisitions and 328 commits per step. The model work (fits + cnn_lstm +
prophet + MC) is about 75 s. Proposed fix: one bulk read of each symbol's tracker history before the
pool starts, and writes buffered in memory and flushed once after the pool in a single transaction
(or by a single writer thread). That turns 328 commits into 1.
Payoff: high. Wall time is 39–47 s per cycle, and summed worker time would drop by an estimated
≥ 60%, which is unmeasured until done. Effort: M. Risk: low–medium (the `should_persist` check must
still happen at flush time; the lookahead perturbation tests must still pass). Money: no.
Kind: Enhancement. The open "CNN-LSTM worker count" item in
`docs/known_issues/daemon_cycle_bottleneck_review_2026_11_24.md` should be decided *after* this,
because lock wait currently masks the real per-worker cost.

**C2. Sentiment document budget is hit on most symbols, and EDGAR is always the source skipped.**
What and why: 1,454× "per-cycle document budget (2000) reached; skipping 'edgar'". GDELT/Yahoo
retries and re-paged FMP headlines spend the budget before EDGAR gets any. Re-order priority or give
each source a sub-budget (`settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE` exists). Better: skip
already-archived documents before they count against the budget.
Payoff: medium (EDGAR is the institutional-weight source). Effort: M. Risk: low. Money: no.
Kind: Enhancement.

**C3. Yahoo RSS and GDELT 429/timeout storms.**
What and why: Yahoo RSS 429 appears 186× (and about 570 per symbol in the older rotations); GDELT has
188 timeouts, 163 cooldowns and 46 abandons. The breakers work, but the first requests of each cycle
still hit a host that was already rate-limiting. Persist the cooldown expiry across cycles (they
are in-process today, so check for a restart reset), and add jitter to the per-symbol fan-out.
Payoff: medium (cycle time; fewer wasted requests). Effort: S–M. Risk: low. Money: no. Kind: Enhancement.

**C4. Per-symbol SQLite reads in `build_context_extras` and in the analyst/earnings/insider feeds.**
What and why: pipeline sweep P4 and P8. `get_trade_history(sym)` runs per symbol even though
`get_trade_histories_batch` exists. Use the batch call.
Payoff: low–medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**C5. Sync I/O on the event loop in `AsyncDataFetchStep`.**
What and why: pipeline sweep P3 (`build_universe_detailed`, `_mark_data_refreshed`, the kill-switch
file read). Move them into `asyncio.to_thread` (CLAUDE.md §Performance).
Payoff: low. Effort: S. Risk: low. The kill-switch *read* only moves threads; its decision is
unchanged. Money: no. Kind: Enhancement.

**C6. EDGAR transport errors don't open the breaker.**
What and why: data sweep P11 (`data/edgar_fundamentals.py:186-229`). A serial pre-warm pays N × 10 s
while sec.gov is unreachable.
Payoff: medium during outages. Effort: S. Risk: low. Money: no. Kind: Enhancement.

## D. Observability

**D1. A per-cycle "degraded inputs" summary line.**
What and why: today the operator has to grep for 20 different signatures. Add one INFO/WARNING per
cycle that counts names with sentiment over budget, Kelly disabled, vol unavailable, heat unmeasured,
attention breaker tripped, stale-quote rejects and fundamentals degraded. Expose it in
`daemon.json` and on the existing Observability screen. Use only counts that are computed; a missing
count is "unavailable", never 0.
Payoff: high (replaces this document's log analysis). Effort: M. Risk: low. Money: no.
Kind: Enhancement (existing screen).

**D2. Log-level hygiene for expected, persistent conditions.**
What and why: the Kelly "insufficient sample" warnings (149+118, and 49,081+29,978 in the older
rotations) and the MetaBootstrap warnings (132) repeat every cycle for a known, expected state. Warn
once per state change and use INFO or a counter otherwise, so real warnings stand out.
Payoff: medium. Effort: S. Risk: none. Money: no. Kind: Enhancement.

**D3. Stale `scan_candidates.json` (20 days old; 42 warnings).**
What and why: the weekday 08:10 discovery refresh (memory: daily discovery scan task) has not
produced output since 2026-11-02. Surface the age on the Agentic Trading / Universe screen, and have
the operator check the scheduled task. The universe still merges the stale candidates.
Payoff: medium (universe freshness). Effort: S (display). Risk: none. Money: no (universe input only).
Kind: Enhancement.

**D4. `risk_gate_blocks.jsonl` grows unbounded.**
What and why: execution sweep P10. The docstring promises a 1,000-line cap that does not exist. The
module is real-money, so this goes to the Operator items section. A safe alternative is a separate
rotation script that never touches the gate's decisions.

**D5. Paper stale-quote rejects on thin names.**
What and why: 17 ERRORs. `sell CRAC` was retried 8× with quotes 3.7–5.2 h old: the exit could not
execute all day, the position stays open, and an ERROR is logged every cycle. NTDOY (an ADR) buys
were rejected at 902–993 s vs the 900 s max (`execution/fmp_paper_broker.py:388-397`,
`PAPER_FILL_MAX_QUOTE_AGE_SECONDS`). During extended hours (always on for paper since 2026-11-25),
price these off the cycle's `ExtendedQuoteBook` bid/ask when it is fresher than the last trade. Log
repeat rejects once per symbol per session.
Payoff: medium (stuck exits distort the paper record). Effort: S–M. Risk: low (paper only; the
fail-closed rule for unknown-age quotes stays). Money: no. Kind: Enhancement.

**D6. `ET` bars: Open/Close outside High-Low (64) and empty FMP intraday payloads (52).**
What and why: one symbol produces most of the DTO_Validator noise. Check whether `ET` (Energy
Transfer) collides with a vendor alias, and add it to the per-symbol data-quality report.
Payoff: low. Effort: S. Risk: none. Money: no. Kind: Enhancement.

## E. Operator UX (webapp)

**E1. Tests for the five untested screens.**
What and why: `RetrospectiveJournal.tsx` (997 lines, only a model-feed sibling test),
`SettingsBrokers.tsx` (306), `PaperOutcomesPanel.tsx` (286), `PilotsManager.tsx` and
`SettingsUniverse.tsx`. Add render and degraded-state tests (honest mock fixtures per CLAUDE.md).
Payoff: medium. Effort: M. Risk: none. Money: no (`SettingsBrokers` displays only). Kind: Enhancement (tests).

**E2. Heat, Kelly-state and vol-fallback status on existing screens.**
What and why: pairs with A1 and D1. Show "heat unmeasured: equity unknown" and "Kelly: N/needed"
on Dashboard/Observability with the live `GET /thresholds` values, not literals.
Payoff: medium. Effort: S–M. Risk: none. Money: no. Kind: Enhancement.

**E3. Rule Tests screen: show the adoption ledger and the cumulative false-adoption bound.**
What and why: `docs/experiments/README.md:111-121` defines the bound 1−0.95^k, but the ledger lives
only in markdown and no adoption is recorded yet. Render it from `rule_study_promotions` on
`RuleTests.tsx` (1,303 lines, already the S3 home).
Payoff: medium (keeps auto-adoption honest). Effort: M. Risk: none. Money: no. Kind: Enhancement.

**E4. API robustness on read endpoints the screens rely on.**
What and why: api sweep P3, P4, P7 and P10. NaN volume, NaN or infinite quote prices, and store
construction outside try/except return raw 500s on `/metrics/signals/{symbol}`, `/data/ladder`, the
paper-broker GETs and `/calibration/*`. Return honest "unavailable" bodies. Keep `client.ts` and
`mock.ts` in parity.
Payoff: medium. Effort: M. Risk: low. Money: no. Kind: Enhancement.

**E5. `/data/universe` reports `effective_count: 0` and "DEFAULT_TICKERS is effective" on a read
failure.**
What and why: api sweep P8. Report the failure as unavailable (CONSTRAINT #4).
Payoff: low–medium. Effort: S. Risk: none. Money: no. Kind: Enhancement.

## F. Paper-research loop

**F1. Honest power and ETA for S1, S2 and S3 on the Rule Tests screen.**
What and why: all three studies are "registered" (2026-11-23/24) with no adoption. Show each arm's
n vs the pre-registered planned n and a projected date at the current entry rate. Show no effect
estimate before planned n, per the README's rules.
Payoff: medium–high (tells the operator when a verdict is due). Effort: M. Risk: low (must not leak
interim results). Money: no. Kind: Enhancement.

**F2. Rule-study auto-adoption counts "could not decide" as OK.**
What and why: execution sweep P8 (`execution/rule_study_promotion.py` `_sleeve_state`). This is a
documented design choice, but it is fail-open for an automated `.env`/store writer. Proposal: fail
closed, so that "no decision" blocks adoption. It changes paper adoption behavior, so the operator
should confirm.
Payoff: medium. Effort: S. Risk: low. Money: no (paper-only keys). Kind: Enhancement (operator confirm).

**F3. Make the S2 ATR-stop arms measurable on deep losers.**
What and why: execution sweep P7. `STOP_MIN_PRICE_RATIO = 0.5` makes a long that is down more than 50%
skip the stop, which biases the S2 comparison against the arms that would have fired. Record those
cases in the shadow ledger as their own outcome ("guard blocked") so the study can be analyzed
honestly. The guard itself stays.
Payoff: medium. Effort: S. Risk: low. Money: no. Kind: Enhancement.

**F4. V3X live configuration: an honest FAIL with Sharpe 0.33 and DSR 0.92.**
What and why: `VALIDATION_STRATEGY_FIX_LOG.md:3561`. The live paper-rules configuration fails while
the family passes (Sharpe 0.79, DSR 0.97). Its skew is −2.96 and kurtosis 106, which points to a few
catastrophic trades. A diagnostic that attributes the left tail to specific rules (stop, run-up cap,
regime floor) should feed the S2/S3 hypotheses. It is a diagnostic, not a gate change.
Payoff: high for research direction. Effort: M. Risk: none (read-only replay). Money: no.
Kind: Enhancement.

**F5. Kelly track-record pace.**
What and why: Kelly stays disabled (149 aggregate warnings) until enough allowlisted model trades
exist since `KELLY_SAMPLE_START_DATE`. Add an ETA (closed trades per week) to the existing
`scripts/feature_freeze_status.py --json` output and the Paper Outcomes panel.
Payoff: low–medium. Effort: S. Risk: none. Money: no. Kind: Enhancement.

**F6. Per-module sleeves vs IC panel cross-check.**
What and why: `ModuleSleeveStep` paper-trades each module's top-K and the IC panel ranks the same
modules. A weekly report comparing sleeve returns against panel IC would catch A2-type contamination
and validate the dynamic weights.
Payoff: medium. Effort: M. Risk: none. Money: no. Kind: Enhancement.

**F7. NEW: needs operator OK — a replacement for the GDELT/Yahoo RSS news path.**
What and why: C3 shows chronic 429s and timeouts from both free sources. FMP news already exists in
the codebase, so moving more weight onto it is an enhancement. A *third* news source would be a new
data source and is not allowed under the data-source policy without the operator.
Kind: NEW: needs operator OK.

---

## Operator items (real money / live execution; not for a headless agent)

| # | Where | Evidence | Proposed fix |
|---|-------|----------|--------------|
| OP1 | `execution/risk_gate.py:396` `max_position_size_check` and `portfolio_heat_check` (~430) | Execution sweep O1: a NaN equity or price passes (`<= 0` and `>` are both False for NaN); in a probe, a qty 1e9 BUY passed. | `math.isfinite` guards, failing closed. |
| OP2 | `execution/risk_gate.py:671` `hmm_regime_check` | Sweep O2: a NaN probability passes the regime veto. | `isfinite` → fail closed. |
| OP3 | `execution/queue_builder.py` `_build_risk_context` `_f()` and `_intent_dict` | Sweep O3/O4: NaN equity, buying power or prices become 0.0, and a NaN `market_value` SELL writes `target_notional=0.0`. | Map to None/null and let the fail-closed checks see "unknown". |
| OP4 | `execution/risk_gate.py` `market_hours_check` | Sweep O6: a Saturday noon reads as open. | Use `shared/market_hours` (holiday- and weekday-aware). |
| OP5 | `execution/macro_snapshot.py` / `compose.py` | Sweep O7: `macro=None` makes the macro/HMM/stress checks pass (documented fail-open). | Fail closed for BUYs when macro is None. |
| OP6 | `api/pilots_api.py:1956` `PUT /observability/macro-gate` | API sweep O1: writes the `DANGEROUS_KEYS` member `MACRO_REGIME_GATE_ENABLED` without typed confirmation. | Require the typed-confirmation contract the other DANGEROUS_KEYS writers use. |
| OP7 | `settings.py` sizing fields (`VOL_TARGET`, `MAX_POSITION_WEIGHT`, `MAX_PORTFOLIO_GROSS`, `KELLY_*`, `MAX_LEVERAGE`) | Sizing sweep O1/P8: they accept NaN, inf and negative values. | `Field(allow_inf_nan=False, ge=0)`, plus `gt=0` for `VOL_TARGET`. |
| OP8 | `data/market_data.py:254` `YFinanceProvider.get_latest_quote` | Data sweep O1: stamps `now()` on a `previous_close` price, so a stale price looks fresh to every freshness check, including the queue's. | Stamp the real market time, or None. |
| OP9 | `data/robinhood_orders.py:493` / login worker / `broker_fills_store.py:231` | Data sweep O2: `fetch_filled_orders(force=True)` swallows errors and returns the stale cache, and the worker then records it. | Surface the failure and skip `record_fills`. |
| OP10 | `execution/risk_gate.py` `_append_block_log` | Execution sweep P10: unbounded `risk_gate_blocks.jsonl`. | Implement the documented 1,000-line cap, or rotate it externally. |
| OP11 | `execution/live_trade_proposals_store.py:122` | Sweep O5: accepts `qty=inf` and a NaN limit price (human approval still gates it). | Validate on create. |
| OP12 | `pipeline/production_steps.py` `AgenticQueueStep._write_shadow` | Pipeline sweep O1: no abandonment check or ownership token on the shadow path. | Add the `is_cycle_abandoned` check (shadow mode only, but it is queue code). |
| OP13 | A1 follow-through | If A1 finds that `dashboard_df`'s heat halt reaches anything the queue reads | Operator sign-off before merging. |
| OP14 | `api/data_api.py` LLM endpoints | API sweep P2: LLM-spending endpoints sit behind the fail-open read token, with no length caps. | Move them to the command tier and add caps (cost, not money movement). |

---

## Ranked top 10 for a headless agent (no operator decision needed)

Ranking is by payoff × safety ÷ effort. All are paper-only or read-only and have targeted tests.

1. **Forecast-tracker bulk read and single flush (C1).**
   "In `forecasting_engine.py` and the forecasting step in `pipeline/production_steps.py` (telemetry
   at `:1748`), the forecast tracker is read and written per symbol from 8 workers. On 2026-11-25 the
   `Forecasting phases` log line showed `tracker_lock_wait` of 187–241 s, read 144–178 s and write
   91–121 s out of about 330 s of summed worker time, with 328 commits per step. Change it to one bulk
   read before the pool and one buffered write transaction after it. Check `pipeline/cycle_abandon.py::should_persist(ctx)` at
   flush time, not at step start. Keep every forecast value bit-identical, and prove it with the
   existing forecasting tests plus a new test that compares buffered and unbuffered outputs on a
   fixture. Run `.venv/bin/python -m pytest tests/test_forecasting_engine.py tests/test_forecast_tracker.py -q -p no:cacheprovider -n 3`.
   Report the before and after phase line from a local synthetic run only if you actually measured
   it, and never claim a live speedup. No new settings and no change to forecasts."
2. **Per-module isolation in `run_pre_compute` / `compute_all*` (B1).**
   "Signals sweep P1: in `signals/registry.py:94`, `:139` and `:171`, one module raising in
   `pre_compute` or `compute` aborts every later module and the StrategyEval step
   (`pipeline/production_steps.py:3554`). Wrap each module call in try/except: log the module name
   and exception at WARNING, leave that module's context fields absent (never 0.0, per
   CONSTRAINT #4), and continue. Add a test in `tests/test_signal_registry.py` with a fake module
   that raises, and assert that the other modules still produce output and the raising module's
   output is missing, not zero. Targeted tests only, with at most -n 3."
3. **Diagnose and fix `_paper_account_equity()` returning None (A1).**
   "The daemon log shows 827 'Portfolio heat unmeasured (NaN; account equity unknown)' warnings over
   2026-11-21..25, which is every cycle, so the paper heat limit never applies.
   `pipeline/production_steps.py:841` `_paper_account_equity()` feeds
   `EvaluationEngine.evaluate_portfolio` at `:4162`. Reproduce it with a test paper store (the root
   conftest isolates the DB; never touch `~/.stockpy_local`). Find which branch returns None (a
   non-finite position mark, an unreadable ledger, a non-positive total) and fix the read so a real
   ledger produces its real equity. A truly unknown equity must stay None. Before you finish, grep
   that `AgenticQueueStep` and `engine/advisory.py` do not read `dashboard_df`'s halted
   `Action_Signal`. If they do, stop and report it as an operator item instead. Tests:
   the relevant `tests/test_production_steps_*.py` files and `tests/test_evaluation_engine.py`."
4. **Keep placeholder module scores out of the IC panel (A2 + A3).**
   "Signals sweep O1/P7: modules with missing input return `score=0.0` (and `lgbm_ranker` returns
   0.5 → 0.0), and `pipeline/production_steps.py:3355` `_module_score_rows` writes them into
   `signal_module_scores_daily`, where `dynamic_weights._rank_ic_rows` ranks them as real scores.
   Make `_module_score_rows` skip outputs that the module marked as missing input (identify the
   existing marker per module; if a module has none, add a reason-string check rather than changing
   aggregation). The aggregated final scores must stay identical; prove it with a test. Add a test
   that a placeholder row is not persisted. Say in the PR that the dynamic weights learned from now
   on change. Tests: the relevant `tests/test_production_steps_*.py`, `tests/test_dynamic_signal_weights_ic.py`, and
   `tests/test_lgbm_ranker_signal.py`."
5. **Insider-feed stamp only on real data (B4) + sector-correlation write gate (B6).**
   "Pipeline sweep P5: in `pipeline/production_steps.py`, `mark_insider_fetched` runs even when
   `fetch_insider_stats` returned `[]` because of a failure, which suppresses retries for
   `FMP_INSIDER_REFRESH_DAYS`. Follow the #1406 analyst-consensus fix: stamp only after a successful
   response, and distinguish 'no insider rows' from 'fetch failed' using whatever the fetcher
   exposes, without inventing a signal. Pipeline sweep P7: give `_apply_sector_selection` →
   `record_correlations` the same `should_persist(ctx)` check every other write in `StrategyEvalStep`
   has. Add one regression test for each. Targeted tests only."
6. **Paper-store and cost-model NaN guards (B8 + B10).**
   "Data sweep P4: `data/paper_account_store.py:1706-1708, 1968-1969, 2925-2941` checks
   `price <= 0.0`, which a NaN passes, and `max(0.0, nan)` settles options as worthless. Replace
   these with `math.isfinite(x) and x > 0` and reject the fill (fail closed). Execution sweep P2:
   `execution/cost_model.py:49` `get_liquidity_tier` maps a NaN market cap to 'illiquid'. Return the
   tier used for an unknown cap explicitly, with a reason, and keep the behavior for a measured
   0.0 cap unchanged. Disclose in the PR that harness costs for NaN-cap names change. Tests:
   `tests/test_paper_account_store.py`, `tests/test_cost_model.py`."
7. **FMP quote validity (B7).**
   "Data sweep P3: `FMPProvider` quotes in `data/market_data.py:1100-1112, 1196-1213` accept
   `price <= 0` or NaN, stop the fallback chain, and get cached by `CompositeProvider`. Reject a
   non-finite or non-positive price the same way `get_latest_trade` does, so yfinance gets a turn
   and nothing bad is cached. Do not touch `YFinanceProvider.get_latest_quote`'s timestamp, which is
   an operator item. Add tests with mocked FMP payloads; no network. Tests: `tests/test_market_data.py`."
8. **Per-cycle degraded-inputs summary + log-level hygiene (D1 + D2).**
   "The daemon log over 2026-11-21..25 needed a 20-signature grep to see that Kelly is disabled
   (267 lines), vol is unavailable (108), heat is unmeasured (827), the sentiment budget is
   exhausted (1,454) and the meta-labelers are undeployable (132). Add one per-cycle summary log
   line, plus a `degraded_inputs` object in the daemon status JSON, that counts these from values
   the cycle already computes. Use null for any count that was not measured, never 0. Downgrade the
   repeated Kelly-insufficient and MetaBootstrap warnings to log once per state change. If you
   expose the object in the status JSON, update `tests/test_state_snapshot_parity.py` as required.
   Do not add a webapp screen; an existing Observability card may read it in a follow-up. Tests:
   the modules you touch."
9. **Stale-quote reject hygiene on paper (D5), logging part only.**
   "17 paper ERRORs: `sell CRAC` was rejected 8× with quotes 3.7–5.2 h old, and NTDOY buys at
   902–993 s vs the 900 s max (`execution/fmp_paper_broker.py:388-397`). Without changing which
   orders fill, log a repeated stale-quote reject for the same symbol and side once per ET session
   at ERROR and later at INFO with a count, and surface a 'stuck exit' list (open main_pipeline
   positions whose SELL was rejected this session) in existing paper telemetry. Pricing off the
   `ExtendedQuoteBook` bid/ask changes fills, so leave it as a separate, reviewed change. Tests:
   `tests/test_fmp_paper_broker.py` and `tests/test_fmp_paper_broker_extended.py`."
10. **Webapp tests for the five untested screens (E1).**
    "`webapp/src/screens/RetrospectiveJournal.tsx` (997 lines; only
    `RetrospectiveJournalModelFeed.test.tsx` exists), `SettingsBrokers.tsx`, `PaperOutcomesPanel.tsx`,
    `PilotsManager.tsx` and `SettingsUniverse.tsx` have no co-located test. Following the existing
    screen tests' patterns, add render, loading, empty and degraded-state tests for each against
    `mock.ts`. Where a fixture is missing an honest degraded shape (null/unavailable, never 0), add
    it to `mock.ts`. Run `npm run --prefix webapp test -- <files>` and
    `npm run --prefix webapp typecheck`. Change no production component."

Not in the top 10, and why: B2 (bounding async steps) has high payoff, but cancelling the broker step
needs review. A12 and F4 are research-heavy. F2 and F3 change paper adoption or stop behavior and
want the operator's nod. A6 needs a decision on which bar convention to use. Everything in the
Operator items section is excluded by the hard limits.
