# Signal: `news_catalyst`

**File:** `signals/news_catalyst.py`  
**Default weight:** 10.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Suppressed (not just down-weighted) during `RECESSION`/`CREDIT EVENT` regimes or `VIX > 30` — see [Regime Gate](#regime-gate) below. Scoring also degrades gracefully when no news provider is configured (`FMP_NEWS_ENABLED`+`FMP_API_KEY` unset).  
**Provider:** FMP-only (Finnhub removed 2026-09) — see [Provider (FMP-only)](#provider-fmp-only) below.  
**Hook pattern:** Two-phase `pre_compute` / `compute`  
**Pilot:** News Catalyst (`news-catalyst`, `pilots/catalog.py`) — no backtest curve
(`validation_strategy_id=None`); backtesting headline sentiment needs point-in-time news
history no free vendor supplies historically — fabricating a headline archive would
violate CONSTRAINT #4. As of 2026-07, `pre_compute()` forward-archives each cycle's
live score to `HistoricalStore.news_history` (`settings.NEWS_HISTORY_CAPTURE_ENABLED`,
default on) so real point-in-time history accumulates going forward — a genuine
backtest becomes possible after roughly 6-12+ months, but not before.

**Multi-source credibility blend (Sentiment Pipeline Phase 3-4, 2026-07):** `compute()`'s
score is now a renormalized weighted blend of the headline component above and a
multi-source (GDELT/EDGAR/Yahoo RSS) credibility-weighted social aggregate read from
`sentiment_ingestion_audit` (see `data/sentiment_sources.py`, `signals/credibility.py`,
`settings.SENTIMENT_SOCIAL_BLEND_WEIGHT`). Gracefully degrades to headline-only when no
social documents exist for a symbol this trading day. Three new introspection columns
(`Credibility_Weighted_Sentiment`, `Bot_Activity_Ratio`, `Aggregated_Source_Credibility`)
surface the raw social aggregate independently of the blended score — see
[Multi-Source Credibility Blend](#multi-source-credibility-blend) below.

---

## Rationale

News sentiment captures fundamental information flow not reflected in price history:
earnings surprises, management changes, regulatory events, macro commentary. A stock
with neutral technicals but strongly positive news sentiment may have a near-term catalyst
that price has not yet discounted.

**Academic support:**
- **Tetlock (2007)** "Giving Content to Investor Sentiment" found that high media
  pessimism predicts downward pressure on market prices, with reversal within days for
  large-caps.
- **Boudoukh et al. (2019)** "Information, Trading and Volatility: Evidence with Public
  Announcements" documented that news releases significantly predict short-term returns
  in a direction consistent with the sentiment of the announcement.

**FinBERT** (Araci, 2019) is a BERT-based language model fine-tuned on financial news
corpora. It outperforms general-purpose sentiment classifiers (VADER, TextBlob) on
financial text by ~10–15 F1 points on the FPB dataset.

---

## Two-Phase Hook

```
pre_compute(universe_df, context):
    For each symbol:
        1. Fetch company headlines (last NEWS_LOOKBACK_DAYS = 7 days) via
           fetch_company_headlines() — FMP-only.
        2. Fetch next earnings date via fetch_next_earnings_any() — same
           FMP-only dispatch.
        3. Score all of this symbol's headlines in one batched score_headlines() call
           (FinBERT, preferred) or per-headline lexicon fallback.
        4. Average the collapsed (positive − negative) headline scores → raw_sentiment ∈ [-1, +1].
        5. Apply earnings proximity multiplier (see below).
        6. Store in self._news_scores[symbol] AND context.news_sentiment_scores[symbol].
        7. Store next earnings date in self._earnings_dt[symbol].

compute(row, context):
    score = context.news_sentiment_scores.get(symbol, 0.0)
    return SignalOutput(score=score, ...)
```

Rate courtesy sleep: 0.12 s per symbol between iterations, unconditional regardless of
which provider actually served the symbol — a fixed, already-accepted per-symbol cost
kept from the pre-FMP-only code so cycle pacing is unchanged. This
paces *fetch* calls only — the FinBERT/lexicon *scoring* step (see below) is local and
batched, so it is never subject to this delay. FMP's own throttle/cooldown
(`data/fmp_client.py`) is independent of this sleep.

---

## Provider (FMP-only)

Added 2026-08 (FMP-first, Finnhub-fallback) after an operator hit a
`FINNHUB_API_KEY is not set ...` error from `scripts/backfill_news_history.py`;
Finnhub was then removed outright in 2026-09 because it was the unreached fallback on the
live config. FMP is now the sole provider.

`signals/news_catalyst.py` exposes two dispatchers:
`fetch_company_headlines(symbol, lookback_days)` and `fetch_next_earnings_any(symbol)`.
Both read FMP only — paginated `data.fmp_client.stock_news` (bounded by
`settings.FMP_NEWS_MAX_PAGES`) / `data.fmp_feeds_company.fetch_earnings_rows` (earnings) —
gated on `settings.FMP_NEWS_ENABLED` + `FMP_API_KEY`. When FMP is off, unconfigured, failing
or has nothing they return the honest empty result (`[]` / `None`); they never raise and never
fabricate. Verified live 2026-08: FMP's `/news/stock` covers ≥6 months of real history.
`pre_compute()`'s provider gate is FMP-only.

`FMP_NEWS_ENABLED`/`FMP_API_KEY` alone do not change `data/sentiment_sources.py`'s
separate `FMPNewsSource` multi-source participant (see
[Multi-Source Credibility Blend](#multi-source-credibility-blend) below) — those are
each independently opt-in via `SENTIMENT_SOURCES`.

### Persisted news store and stored earnings dates (FMP PR 3, 2026-12-01)

Headlines come from `data/fmp_news_store.py`, one persisted per-symbol article store
(`LOCAL_DATA_ROOT/fmp_news/news.db`) shared with `FMPNewsSource`. It replaces the in-memory
`_HEADLINE_CACHE` (lost on restart, full refetch every 3-6 h). Once a symbol's window is stored, a
cycle asks FMP only for the newest gap: one `FMP_NEWS_INCREMENTAL_PAGE_LIMIT` (20) page from the
date of the stored coverage end minus a day, paging on only while every row is new; nothing at all
when `FMPNewsSource` fetched the symbol in the last 5 minutes. A full walk runs on a cold store, a
coverage gap, or the jittered weekly safety re-walk (`NEWS_HEADLINE_FULL_REFRESH_SECONDS`, default
604800, was 21600). The served window is unchanged: articles published from 00:00 ET of the UTC date
`NEWS_LOOKBACK_DAYS` ago up to now, newest first, never one published after now. The article body
(`summary`) is no longer kept or returned (nothing read it). Details: `docs/FMP_INTEGRATION.md` §15.

`fetch_next_earnings_any` reads the `earnings_events` table the pipeline's earnings feed keeps
current (only the rows of the symbol's latest fetch, and only while that fetch is at most
`max(FMP_EARNINGS_STALE_HOURS, FMP_EARNINGS_REFRESH_HOURS) + 24` h old); a symbol the table does
not hold falls back to `fetch_earnings_rows` behind its 6 h cache. The proximity math is unchanged.

---

## Regime Gate

News/social sentiment is noisiest exactly when it matters least — during systemic panics,
headline flow reflects fear and forced deleveraging rather than idiosyncratic company
information. `NewsCatalystSignal.is_active_in_regime()` returns `False` (fully suppressing
the module's contribution to `final_score`/`score_log`, per `SignalAggregator.aggregate()`'s
handling of regime-gated modules) whenever:

- `macro.market_regime` is `RECESSION` or `CREDIT EVENT`, OR
- `macro.vix > 30.0`

This mirrors `signals/rsi2_mean_reversion.py`'s regime gate exactly (same thresholds), rather
than inventing a parallel mechanism. `compute()` still runs every cycle regardless — its raw
score remains visible in the aggregator's `outputs` dict for introspection — but a suppressed
cycle contributes nothing to the aggregate score, the explainer log, or `meta_label_composite`.

---

## Earnings Proximity Multiplier

News near an earnings announcement is unreliable — sentiment reflects speculation and
positioning rather than confirmed fundamentals. The multiplier suppresses the signal:

| Window | Multiplier | Rationale |
|--------|------------|-----------|
| Within 48 h of earnings | **0.0** (fully suppressed) | Pre-earnings positioning noise |
| 3–7 days before earnings | **0.5** (dampened) | Approaching the event |
| 0–24 h after earnings | **0.5** (dampened) | Post-announcement whipsaw |
| > 7 days from earnings | **1.0** (full) | Clean fundamental signal |

Configurable via `NEWS_EARNINGS_SUPPRESS_HOURS` (default 48) and
`NEWS_EARNINGS_DAMPEN_DAYS` (default 7).

**Date-only earnings dates.** FMP's earnings `date` is usually date-only (`"2026-11-20"`).
Since 2026-11-18 `_parse_earnings_datetime` reads it as the END of that US session,
16:00 America/New_York converted to UTC (21:00 UTC in winter, 20:00 UTC in summer); a value
that already carries a time is unchanged. Reading it as 00:00 UTC (the old behaviour) put an
after-the-close report ~21 h early: with `now` = 2026-11-18 20:00 UTC, a 2026-11-20 report is
49 h away (dampened, 0.5), not 28 h (suppressed, 0.0); and the morning after an after-close
report it is still inside the 24 h post-earnings window (kept by `fetch_next_earnings_any`'s
`dt >= now - 24h` filter, 0.5) instead of being dropped (1.0).

**The social half of the blend is gated too (2026-11-30).** The multiplier used to scale only
the headline score (in `_score_via_provider`); the credibility-weighted social aggregate
(`SENTIMENT_SOCIAL_BLEND_WEIGHT` share, or the whole score when no headline was measured) bypassed
it, so a symbol 10 hours from earnings still traded on full-strength social sentiment.
`_social_earnings_multiplier(symbol)` now damps the social score by the same multiplier in
`compute()` (via `_measured_inputs`) and in the archived blend (`_build_archive_scores`), so
`hw*(headline*m) + sw*(social*m) = m * blend` and the live signal and `news_history` agree.
Symbols with no known earnings date (or no earnings fetch) stay full strength.

**Known limit:** a failed earnings fetch returns `None`, which is read as "not near
earnings" (multiplier 1.0). The module cannot tell "no earnings soon" from "could not check".

---

## FinBERT vs Lexicon Fallback

```
IF FINBERT_ENABLED=True AND transformers/PyTorch available:
    Load once at process start via _get_finbert_pipeline()
    Score in batches of FINBERT_BATCH_SIZE headlines per forward pass (score_headlines()),
    returning the full 3-class softmax {"positive", "neutral", "negative"} per headline.
ELSE (transformers ImportError OR FINBERT_ENABLED=False):
    Lexicon fallback, per headline:
        score = (positive_word_count − negative_word_count)
                / max(1, positive_word_count + negative_word_count)
        represented as the same softmax-shaped dict for API uniformity
        (see _lexicon_softmax — not a calibrated probability distribution).
```

The lexicon uses ~115 domain-specific words: "bullish", "beat", "exceeds", "acquisition"
(positive) vs. "miss", "downgrade", "investigation", "lawsuit" (negative). No word is in both
lists (`test_word_lists_do_not_overlap`): "guidance" is in neither, so the verb decides
("raises guidance" +1, "cuts guidance" −1). Known limits: words are matched exactly and without
context, so "oil price drops help airline" scores −1, and a hyphenated word is one token
("record-breaking" scores 0).

Both paths ultimately collapse to a directional score ∈ [−1, +1] via
`positive − negative` net probability mass (`_distribution_to_signed`) wherever a single
scalar is needed (e.g. averaging a symbol's headlines, or the legacy `_score_headline()`
contract). The FinBERT path is significantly more accurate but requires a ~400 MB model
download on first use and a CPU/GPU fast enough for batched inference (`torch>=2.13.0`
in `requirements.txt` provides the backend for `transformers>=5.10.0`).

### Batched scoring (`score_headlines()`)

Headlines are no longer scored one at a time. `signals.news_catalyst.score_headlines(
headlines, pipeline=...)` encodes `settings.FINBERT_BATCH_SIZE` (default 16) headlines per
forward pass, truncating each to 512 characters (matching the pipeline's own
`truncation=True, max_length=512`), and returns one full softmax dict per headline in
input order. `_score_headline(headline, pipeline)` — the pre-batching single-headline
function every existing caller (e.g. `data/sentiment_sources.py`) still depends on — is now
a thin, cache-bypassing wrapper around `score_headlines()` for a single item; its
signature and `float ∈ [-1, 1]` return contract are unchanged.

### Content-hash score cache (`finbert_score_cache`)

Without a cache, the same unchanged headline gets re-scored by FinBERT every cycle it
remains inside the `NEWS_LOOKBACK_DAYS` window. `score_headlines()` now checks
`data/historical_store.py`'s `finbert_score_cache` table first — keyed on a SHA-256 hash
of the raw headline text, **not** a date — and only scores cache misses, writing fresh
results back before returning. This is content-hash, not time-based, keying: a lookup for
unchanged text is not a lookahead risk, since the score is a pure, deterministic function
of the text alone and a cycle can only ever look up a hash for a headline it has *already*
fetched (from either provider) this cycle (see the `finbert_score_cache` DDL comment and
`tests/test_news_catalyst.py::TestFinbertScoreCacheLookaheadSafety` for the explicit proof).
**Only FinBERT scores are cached (2026-11-30).** The key is the SHA-256 of the scorer-tagged text
(`"finbert\x1f" + text`) and `score_headlines()` writes back only scores a loaded FinBERT pipeline
actually returned. The keyword-lexicon fallback (no pipeline, a failed batch, a parse error) is
recomputed each time and never stored: before, a lexicon score cached while FinBERT was
unavailable was later served as a FinBERT score for the same headline. Rows written under the old
bare-text key are simply never read again (the cache re-warms with real FinBERT scores; old rows
stay in the table and count in the Pilots archived-score total until pruned).
Gated by `settings.FINBERT_SCORE_CACHE_ENABLED` (default `True` — a pure performance
optimization with identical outputs) and degrades gracefully to "score fresh, skip the
cache" when `settings.HISTORICAL_STORE_ENABLED` is `False` or the DB is otherwise
unavailable.

**New settings:**

| Setting | Default | Purpose |
|---------|---------|---------|
| `FINBERT_BATCH_SIZE` | `16` | Headlines per FinBERT forward pass in `score_headlines()`. Only consulted when a real pipeline is loaded. |
| `FINBERT_SCORE_CACHE_ENABLED` | `True` | Cache FinBERT scores (never the lexicon fallback) by headline content hash so unchanged headlines aren't re-scored every cycle. |

---

## On-Demand Detail Bundle (`get_symbol_news_catalyst_details`)

`get_symbol_news_catalyst_details(symbol, lookback_days=7, max_headlines=5)` is a separate,
synchronous, single-symbol helper — distinct from `NewsCatalystSignal.pre_compute()`'s
once-per-cycle, whole-universe batch path above. It exists for API consumers that need a
detailed, per-request view of a symbol's news catalyst (e.g. `api/metrics_api.py`'s
`GET /metrics/sentiment/{symbol}`, which runs it alongside `SentimentRiskEngine.get_live_sentiment`
via `asyncio.gather` — wrapped in `asyncio.to_thread` since it does blocking network I/O + FinBERT
inference and must never stall the event loop).

It reuses the exact same building blocks as the per-cycle path — `fetch_company_headlines`/
`fetch_next_earnings_any` (FMP-only), `score_headlines()` (respecting
`settings.FINBERT_ENABLED`, so an operator's explicit lexicon-only override is honored here too,
not silently bypassed), and `_earnings_proximity_multiplier()` — so the two paths cannot silently
drift apart on earnings-window thresholds or provider selection.

Return shape:

```python
{
  "symbol": str,
  "headlines": [
    {"title": str, "publisher": str, "url": str | None, "published_at": str | None,
     "score": float, "probabilities": {"positive": float, "neutral": float, "negative": float}},
    ...
  ],
  "earnings_catalyst": {
      "next_earnings_date": str | None, "hours_to_earnings": float | None,
      "status": "normal" | "suppressed" | "dampened", "multiplier": float,
  },
  "provider_used": "fmp" | "none",
  "source_breakdown": {"<publisher>": int, ...},
  "raw_sentiment_avg": float | None,
  "dampened_sentiment_score": float | None,
}
```

Notes:
- `headlines` is capped to the `max_headlines` most-recent items (by the raw provider's own
  `datetime` field), not the full lookback-window batch.
- `probabilities` is the full FinBERT 3-class softmax per headline (`positive`/`neutral`/
  `negative`), not a single collapsed scalar — the lexicon fallback represents its signed score
  in the same shape via `_lexicon_softmax()` for API uniformity (exactly one of
  `positive`/`negative` nonzero, remaining mass as `neutral`).
- `provider_used` is derived from an internal `"_provider"` tag (`"fmp"`) that
  `fetch_company_headlines()` now stamps onto each returned item — `"none"` when zero headlines
  were returned.
- `source_breakdown` counts headlines per publisher string (from each item's `source`/
  `publisher`/`site` field) — always present, even when empty (`{}` for zero headlines).
- `raw_sentiment_avg`/`dampened_sentiment_score` are `None` (never a fabricated `0.0` —
  CONSTRAINT #4) when there were zero headlines to score this call. When headlines exist,
  `dampened_sentiment_score = raw_sentiment_avg * earnings_catalyst["multiplier"]`.
- `earnings_catalyst.status` is derived directly from the multiplier's own return value
  (`0.0` → `"suppressed"`, `0.5` → `"dampened"`, `1.0` → `"normal"`) rather than a second,
  independently-thresholded comparison against `NEWS_EARNINGS_SUPPRESS_HOURS`/
  `NEWS_EARNINGS_DAMPEN_DAYS` — one implementation of the threshold logic, not two that could
  drift apart.
- Never raises (CONSTRAINT #6): any unexpected failure degrades to the honest empty-headlines
  shape (`provider_used="none"`, `earnings_catalyst.status="normal"`, `multiplier=1.0`,
  both averages `None`), logged at DEBUG.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| `FMP_NEWS_ENABLED`+`FMP_API_KEY` not both set | `pre_compute` skips all provider calls; every symbol gets `sentiment = 0.0`. Module is informationless, not broken. |
| `FMP_NEWS_ENABLED=True` but the FMP request fails/returns nothing for a symbol | `fetch_company_headlines`/`fetch_next_earnings_any` return `[]`/`None` for that symbol — never raises. Since FMP PR 3 a failed fetch serves what the news store already holds for the window; with nothing stored it is logged as unavailable (the store's `available=False`) and the symbol's archive score is NaN, not a neutral reading. |
| News store DB unreadable | `ensure_fresh` logs it and serves the articles this call fetched (no coverage recorded); never raises. |
| FMP request beyond `FMP_NEWS_MAX_PAGES` pages of real history in the window | Older articles past the page ceiling are an honest, logged gap (CONSTRAINT #4) — not silently treated as "no news". Only relevant to `scripts/backfill_news_history.py`'s wide historical windows; a live per-cycle `NEWS_LOOKBACK_DAYS`-day fetch rarely approaches the ceiling. |
| `transformers` ImportError (no PyTorch) | Automatic fallback to lexicon. Logged at INFO, not WARNING — this is a supported configuration. |
| FinBERT batch inference error/OOM on CPU | An exception inside `score_headlines()`'s batch call is caught; that whole batch falls back to the lexicon per-headline. |
| `finbert_score_cache` read/write failure | Logged at DEBUG and swallowed; `score_headlines()` scores fresh instead (CONSTRAINT #6) — never blocks scoring. |
| No headlines in lookback window | score = 0.0 (no news ≠ neutral news, but we treat it as neutral to avoid punishing quiet periods). |
| Symbol with no coverage from either provider | empty news list → score = 0.0. |
| Live Robinhood queue (`engine/advisory.py` → `StrategyEngine.evaluate_security`) | Fixed 2026-11-17 (scoring-parity Phase 1, reason C): `compute()` reads `row["Symbol"]` (or `Ticker`), which the per-symbol row lacked, so every live-queue symbol scored 0. The row now carries `Symbol`, and `news_sentiment_scores` / `earnings_dates` / `sentiment_credibility_scores` are copied into the context from `context_extras` with the other pre-computed fields. See [`docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`](../known_issues/scoring_path_divergence_live_queue_2026_11.md). |

`SignalOutput.confidence` (diagnostics/LLM-commentary-facing only — not consumed by
`SignalAggregator`'s weighted-sum trading math) reports `0.75` when the symbol had a genuinely
scored headline this cycle, `0.5` otherwise (no provider configured, symbol absent from the
universe, or a real zero-headline/fetch-error day). It is derived from `self._news_archive_scores`
— the archive-only score `NewsCatalystSignal.__init__` documents as staying genuinely `NaN` exactly
on a zero-headline/fetch-error day (see `_score_via_provider`) — not from mere presence in
`self._news_scores`, which is always populated with a deliberate `0.0` fallback once a provider is
configured, so presence alone can't distinguish a real quiet day from a fabricated neutral one.

---

## Multi-Source Credibility Blend

**Opt-in master switch:** `pre_compute()`'s multi-source ingestion step (the write side —
`_run_multi_source_ingestion()`, calling `data/sentiment_sources.py`'s `CompositeSentimentSource`)
is gated behind `settings.SENTIMENT_INGESTION_ENABLED`, **default `False`**. Until an operator
sets it `True` in `.env`, this is a complete no-op — no network call is attempted for any symbol,
and `sentiment_ingestion_audit` never accumulates a single row no matter how much time passes.
This exists because two of the sources (Yahoo RSS, GDELT) need no API key, so — unlike
FMP/EDGAR, which already degrade to a no-op when their credentials/flags are absent — they
have no other way to stay quiet by default. **Turning this on is the one action required** for
the point-in-time archive to start accumulating toward `SENTIMENT_PIT_MIN_MONTHS`; nothing else
needs to be done afterward — it runs automatically every cycle from then on.

**Backfill: waiting isn't the only way to reach archive depth.** GDELT, SEC EDGAR and
FMP all have genuine historical archives (FMP's `/news/stock` verified live 2026-08 to cover ≥6
months — see [Provider (FMP-only)](#provider-fmp-only) above) — `scripts/backfill_sentiment_history.py`
(the `sentiment_ingestion_audit` multi-source backfill) and `scripts/backfill_news_history.py`
(the `news_history` FMP-specific backfill) can both pull real, already-existing history
into their respective tables right now, with **zero credibility bias** for the institutional
sources (`credibility_weight=1.0` regardless of when they're scored). Yahoo RSS cannot backfill at all (a live feed, no historical archive).
`HistoricalStore.get_sentiment_archive_depth_by_source()` reports depth per source, so a future
Phase 5 validation run should check institutional-source depth and social-source depth *separately*
rather than one blended number that would overstate confidence in the weaker component.

`pre_compute()` additionally reads the current trading day's aggregate from
`HistoricalStore.get_sentiment_aggregate_by_symbol()` — populated at ingest time by
`data/sentiment_sources.py`'s `CompositeSentimentSource` (Yahoo RSS/GDELT/EDGAR/FMP
documents, deduplicated twice — an exact within-source hash plus a cross-source Jaccard
fuzzy-title pass so the same wire story picked up by two different sources (e.g. Yahoo RSS and
Google News both carrying an identical headline) doesn't double-count, scoped per trading-day so
the same story on two different days is real, distinct coverage; see `CompositeSentimentSource
.fetch_all()`'s own docstring for the mechanics — `FMPNewsSource`, `name="fmp_news"`, is opt-in via
`SENTIMENT_SOURCES`, not in the default)
and `signals/credibility.py`'s per-document
credibility scoring (`S_authority`/`S_humanity`/`S_verification` sub-scores → a
`credibility_weight` in `[0.1, 1.0]` that discounts low-authority/bot-like social documents at
the aggregate level, before this signal ever sees them).

`compute()`'s final score is:

```
score = (1 - w) * headline_score + w * credibility_weighted_social_score
```

where `w = settings.SENTIMENT_SOCIAL_BLEND_WEIGHT` (default 0.4) — the two weights always sum
to 1.0 by construction. The blend is used only when BOTH sides were measured this cycle
(graduated degrade, the same rule `_build_archive_scores` uses for `news_history`):

| Headline scored this cycle (`_news_archive_scores` not NaN) | Social aggregate present (finite) | Score |
|---|---|---|
| yes | yes | `(1 - w) * headline + w * social` |
| yes | no | headline alone |
| no | yes | social alone |
| no | no | 0.0, the existing "no signal" result (confidence 0.5) |

Until 2026-11-18 an unmeasured headline (the `0.0` placeholder `_news_scores` keeps on a
zero-headline / fetch-error / no-provider day) was still blended in, so a real social reading
of 0.5 scored `0.6*0 + 0.4*0.5 = 0.20` instead of 0.5. `News_Sentiment`'s own meaning is
never altered by this blend.

Institutional/editorial sources (FMP, Yahoo RSS, GDELT, EDGAR) carry no author/follower
metadata and are treated as fully credible (`credibility_weight = 1.0`) by policy, not by a
fabricated per-document measurement — this is a deliberate modeling choice documented in
`signals/credibility.py`'s module docstring, not an attempt to infer authority for editorial copy.

---

## Config / New Columns

Added to `config.COLUMN_SCHEMA`:
- `News_Sentiment` — average headline score ∈ [−1, +1] (headline component only — FMP-only since 2026-09 — unchanged meaning)
- `Earnings_Date` — next earnings date as ISO string or empty
- `Credibility_Weighted_Sentiment` — mean credibility-weighted social score for the trading day (NaN if no social documents)
- `Bot_Activity_Ratio` — mean `is_bot` flag across the trading day's social documents (percent)
- `Aggregated_Source_Credibility` — mean `credibility_weight` across the trading day's social documents

`Correlation_Cluster` (also in COLUMN_SCHEMA) is populated on-demand in the GUI Reports
tab via `research_engine.compute_correlation_clusters()`, not by this module.

---

## Empirical Notes

- At 10.0 weight, a perfectly positive sentiment score (+1.0) contributes +10 pts to the
  aggregate — meaningful but not dominant. A strong fundamental signal (macro + value +
  momentum) of 60+ pts will not be overruled by a single strong news day.
- The 7-day lookback matches the typical "holding the news" period for institutional
  investors before position-building starts. Longer windows (30 days) dilute the signal
  with stale headlines; shorter windows (1–2 days) capture momentum rather than
  fundamental reassessment.
- For earnings-calendar-sparse symbols (e.g. monthly-dividend payers), the earnings
  proximity multiplier defaults to 1.0 (full signal) — the suppression only fires when
  `fetch_next_earnings_any()` (FMP-only) returns a valid
  next-earnings date.
