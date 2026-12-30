"""
Historical Store — Tier 2.3 Phase 1 + Phase 2 + Phase 3
=========================================================
Persistent OHLCV bar cache, Robinhood account snapshot store, fundamentals
history, and FRED macro series backed by ``quant_platform.db``.

Phase 1 — price_bars
    Every run currently re-fetches ~2 years of bars per symbol from yfinance even
    though a bar recorded yesterday will never change.  This phase intercepts that
    fetch, returns cached rows, and tops up only the delta (yesterday → today).
    Two exceptions are handled in ``get_bars()``: an adjusted vendor DOES rescale
    every earlier price on a split or ex-dividend (detected on the top-up's
    overlap → full re-backfill), and today's bar changes until the close (an
    in-progress bar is refreshed until it was stored after 16:30 ET).

Phase 2 — account_snapshots / account_positions
    Persist Robinhood account snapshots so the GUI can display holdings even when
    no live login is available.  Three-tier read order in
    ``data/robinhood_portfolio.fetch_account_snapshot``: DB → JSON cache → live.

Phase 3 — fundamentals_history + macro_history
    Persist FMP/Yahoo fundamentals snapshots (daily) and FRED macro series
    (incremental by date) so the pipeline avoids redundant provider calls on every
    run.  ``get_fundamentals()`` caches typed columns + raw_json for PIT replay.
    ``get_macro()`` tops up only the missing date range from FRED.

    **PIT-fundamentals note**: the ``raw_json`` column in ``fundamentals_history``
    accumulates real point-in-time (PIT) fundamentals starting from the day Phase 3
    ships.  After ≥ 90 days of accumulated history the
    ``tests/test_validation_multifactor.py`` harness could be extended to the
    Value/Quality factors (book-to-market, earnings yield, ROE, operating margin)
    using ``get_fundamentals_history(symbol).raw_json`` — but that extension is
    out-of-scope for Phase 3 and must not be implemented here.

Design
------
* **raw sqlite3 + WAL** — same pattern as ``forecasting/forecast_tracker.py``.
* **Dead-letter resilient** (CONSTRAINT #6): every public method wraps its body
  in try/except; failures log at WARNING and return an empty sentinel.
* **No fabricated data** (CONSTRAINT #4): empty DB + failed live fetch returns an
  empty DataFrame / None / {}; zero-filled or synthetic rows are never returned.
  Missing fundamentals fields → NaN, NEVER 0.0.
* **Identical shape contract for bars**: ``get_bars()`` returns a tz-naive
  ``DatetimeIndex`` with columns ``[Open, High, Low, Close, Volume]``.
* **AccountSnapshot is the in-memory truth** (CONSTRAINT #1): the DB tables are
  derived FROM the dataclass; the dataclass shape is never modified here.
* **One module, one DB file**: all tables live in ``quant_platform.db`` alongside
  ``trades``, ``iv_history``, ``forecast_errors``.
* **Bandit B608 (SQL injection) false positives, by design**: every query below
  that Bandit's static scanner flags for f-string/``+``-built SQL only ever
  interpolates a fixed-length ``?``-placeholder count string (``",".join("?" for
  _ in ...)``) or one of a small set of hardcoded literal clause fragments
  (``date_clause``, ``limit_clause``, column-name constants) selected by a plain
  ``if``/ternary -- never a runtime VALUE. Every real value is bound through the
  parameterized ``?`` placeholders passed as ``conn.execute()``'s second
  argument, never string-interpolated. Reviewed and marked ``# nosec B608`` at
  each site rather than skipped file-wide, so a genuine future SQL-injection
  bug (a raw value interpolated directly into a query string) still trips the
  scanner.

Tables
------
price_bars          — OHLCV bars keyed by (symbol, date)
account_snapshots   — account-level snapshot (equity, buying power, dividends)
account_positions   — per-symbol positions linked to a snapshot_id FK
fundamentals_history — daily fundamentals snapshot per symbol + raw_json
macro_history       — FRED series values keyed by (series_id, date)
news_history        — forward-archived per-symbol news-sentiment score. Read via
                       get_news_sentiment_history() (a display-only chart series,
                       e.g. sentiment-vs-VIX) — still no BACKTEST reader; the
                       archive is too young for a point-in-time backtest claim.
                       See signals/news_catalyst.py and pilots/catalog.py.
sentiment_ingestion_audit — per-DOCUMENT sentiment ingestion audit trail
                       (Sentiment Pipeline Phase 2), keyed by ingest_id;
                       see save_sentiment_documents() / resolve_trading_day()
finbert_score_cache — content-hash (SHA-256 of headline text) cache of a
                       headline's FinBERT/lexicon 3-class softmax score, so
                       an unchanged headline is not re-scored every cycle;
                       see signals/news_catalyst.py's score_headlines() and
                       the DDL comment above for why this is not a lookahead
                       risk. Unrelated to sentiment_llm_verification_cache
                       (that one caches an LLM credibility verdict).
etf_holdings        — NO LONGER CREATED OR READ (2026-09, step 4f). It held
                       the ETF constituent baskets written by the archived
                       legacy/data/etf_holdings.py. This module stopped
                       creating the table and dropped its accessors; an
                       existing DB keeps the table and its rows untouched
                       (nothing drops it).
"""

from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import logging
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

# Module-level binding (not a lazy import inside __init__) so the root
# conftest.py's _isolate_historical_store_db_in_tests fixture can redirect
# bare HistoricalStore() constructions away from the operator's live DB by
# patching ``data.historical_store.resolve_database_url`` -- the same
# _isolate_*_db_in_tests pattern every sibling store uses.
from data.bar_cleaning import drop_interior_gaps, join_bars, last_close_day, usable_rows
from db_config import resolve_database_url
from numeric_utils import mean_of_available

if TYPE_CHECKING:
    from data.robinhood_portfolio import AccountSnapshot

logger = logging.getLogger(__name__)

# Fundamentals key mapping: yfinance .info key → typed DB column name.
# Provider payloads are already mapped to yfinance-style keys before arriving
# at this layer (Yahoo/FMP fundamentals providers in data/market_data.py).
_FUND_KEY_MAP: Dict[str, str] = {
    "trailingPE":         "pe_ratio",
    "priceToBook":        "pb_ratio",
    "returnOnEquity":     "roe",
    "dividendYield":      "dividend_yield",
    "marketCap":          "market_cap",
    "trailingEps":        "eps",
    "operatingMargins":   "operating_margin",
    "debtToEquity":       "debt_to_equity",
}

# Typed DB column names for fundamentals.  Order must match INSERT/SELECT.
_FUND_DB_COLS = [
    "pe_ratio", "pb_ratio", "roe", "dividend_yield",
    "market_cap", "eps", "operating_margin", "debt_to_equity",
]

# ─────────────────────────────────────────────────────────────────────────────
# DDL — price_bars (Phase 1)
# ─────────────────────────────────────────────────────────────────────────────

_PRICE_BARS_DDL = """
CREATE TABLE IF NOT EXISTS price_bars (
    symbol     TEXT    NOT NULL,
    date       TEXT    NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    adj_close  REAL,
    volume     INTEGER,
    source     TEXT    NOT NULL,
    fetched_at TEXT    NOT NULL,
    PRIMARY KEY (symbol, date)
)
"""

_PRICE_BARS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_price_bars_symbol_date
    ON price_bars (symbol, date)
"""

# One row per symbol whose WHOLE stored price_bars history has been compared
# with the vendor's current adjusted scale (the one-time deep scale check in
# ``_get_bars_db_path``; see ``_SCALE_CHECK_VERSION``). Additive
# ``CREATE TABLE IF NOT EXISTS``: no ``CURRENT_SCHEMA_VERSION`` bump needed.
_PRICE_BARS_SCALE_CHECK_DDL = """
CREATE TABLE IF NOT EXISTS price_bars_scale_check (
    symbol     TEXT    PRIMARY KEY,
    version    INTEGER NOT NULL,
    checked_at TEXT    NOT NULL
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — account_snapshots + account_positions (Phase 2)
# ─────────────────────────────────────────────────────────────────────────────

_ACCOUNT_SNAPSHOTS_DDL = """
CREATE TABLE IF NOT EXISTS account_snapshots (
    snapshot_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at      TEXT    NOT NULL,
    buying_power    REAL,
    total_equity    REAL,
    total_dividends REAL,
    source          TEXT    NOT NULL
)
"""

_ACCOUNT_SNAPSHOTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_acct_snap_ts ON account_snapshots(fetched_at)
"""

_ACCOUNT_POSITIONS_DDL = """
CREATE TABLE IF NOT EXISTS account_positions (
    snapshot_id      INTEGER NOT NULL,
    symbol           TEXT    NOT NULL,
    qty              REAL,
    avg_cost         REAL,
    current_price    REAL,
    market_value     REAL,
    unrealized_pl    REAL,
    dividends_received REAL,
    name             TEXT,
    PRIMARY KEY (snapshot_id, symbol),
    FOREIGN KEY (snapshot_id) REFERENCES account_snapshots(snapshot_id)
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — fundamentals_history (Phase 3)
# ─────────────────────────────────────────────────────────────────────────────

_FUNDAMENTALS_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS fundamentals_history (
    symbol          TEXT NOT NULL,
    as_of           TEXT NOT NULL,
    pe_ratio        REAL,
    pb_ratio        REAL,
    roe             REAL,
    dividend_yield  REAL,
    market_cap      REAL,
    eps             REAL,
    operating_margin REAL,
    debt_to_equity  REAL,
    raw_json        TEXT,
    report_date     TEXT,
    source          TEXT NOT NULL,
    fetched_at      TEXT NOT NULL,
    PRIMARY KEY (symbol, as_of)
)
"""

# Additive migration for pre-existing databases created before the
# ``report_date`` column existed (validation/pit_fundamentals.py, PIT
# fundamentals audit). ``report_date`` is the genuine announcement/quarter-
# end date recovered from the provider's raw payload (yfinance
# ``mostRecentQuarter``/``lastFiscalYearEnd``), persisted as its own column
# so PIT audits don't have to re-parse ``raw_json`` on every read. NULL when
# the provider didn't expose a usable date (never fabricated — CONSTRAINT #4).
# SQLite has no "ADD COLUMN IF NOT EXISTS"; ``_ensure_tables`` probes
# ``PRAGMA table_info`` first and only issues the ALTER when the column is
# genuinely missing, so this is idempotent and safe to run on every startup.
_FUNDAMENTALS_HISTORY_ADD_REPORT_DATE_DDL = """
ALTER TABLE fundamentals_history ADD COLUMN report_date TEXT
"""

# `CREATE INDEX IF NOT EXISTS` with the SAME name is a silent no-op when an
# index of that name already exists — so widening the column list below (a
# single-column `symbol` index to a composite `(symbol, as_of DESC)` index)
# would otherwise never actually take effect on any pre-existing DB. The
# DROP immediately before the CREATE (see `_ensure_tables`) makes the
# improved index actually replace the old one, every startup.
_FUNDAMENTALS_HISTORY_INDEX_DROP_DDL = """
DROP INDEX IF EXISTS idx_fund_history_symbol
"""

_FUNDAMENTALS_HISTORY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_fund_history_symbol
    ON fundamentals_history (symbol, as_of DESC)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — macro_history (Phase 3)
# ─────────────────────────────────────────────────────────────────────────────

_MACRO_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS macro_history (
    series_id   TEXT NOT NULL,
    date        TEXT NOT NULL,
    value       REAL,
    source      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (series_id, date)
)
"""

_MACRO_HISTORY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_macro_history_series
    ON macro_history (series_id, date)
"""

# Pending-observation retry for get_macro() (2026-11-23). FRED posts some
# daily series (VIXCLS, BAMLH0A0HYM2) a business day late, often after the
# daemon's first cycle of the day. The top-up then stores that day as a NULL
# row (another series already has the date), and the MACRO_REFRESH_HOURS
# window kept the NULL for up to a day, so the HMM's newest complete feature
# row lagged a session behind what FRED had already published.
# A trailing NULL counts as "pending" only when the series' last real value is
# at most this many calendar days older than the NULL row: daily series end
# 1-4 days back (a weekend plus one holiday), monthly ones (UNRATE, FEDFUNDS,
# SAHMREALTIME) weeks back, so they never trigger the retry.
_MACRO_PENDING_MAX_GAP_DAYS = 5
# Minimum age (hours) of the last fetch before a pending observation is
# retried: at most one extra FRED request per hour while it stays pending.
_MACRO_PENDING_RETRY_HOURS = 1.0

# Incremental FRED top-up for get_macro() (2026-12-01). Once macro_history holds a
# series, a refresh asks FRED only for the tail it lacks, not the whole history
# (UNRATE goes back to 1948, T10Y2Y to 1976, nine series in all). The window starts
# this many days before each series' newest real observation, because FRED revises
# recent values (daily spreads are restated for days, BLS restates the two prior
# months of a monthly series) and a revised overlap value must replace the stored
# one. 120 days covers both with slack.
_MACRO_REVISION_OVERLAP_DAYS = 120
# Rows older than the overlap are never re-fetched incrementally, so a full pull is
# forced once the OLDEST row's fetched_at is this many days old. That heals what an
# overlap cannot reach: January's seasonal-adjustment revision of UNRATE (it restates
# five years), a newly-available optional series' missing history, any gap.
_MACRO_FULL_REFRESH_DAYS = 90
# A series whose newest real value is older than this (a discontinued series) is left
# out of the incremental window's start, or one dead series would widen every pull.
_MACRO_LIVE_SERIES_MAX_AGE_DAYS = 400


def _monotonic_now() -> float:
    """Monotonic clock for get_macro's empty-series memory (patchable in tests)."""
    return time.monotonic()

# ─────────────────────────────────────────────────────────────────────────────
# DDL — news_history (forward-archive only; see signals/news_catalyst.py)
#
# Persists each cycle's live FinBERT/lexicon news-sentiment score per symbol
# going forward from whenever this ships. Deliberately NOT consumed by any
# backtest today — there is no honest way to backtest a signal with zero
# prior history. This table exists purely so that after ~6-12+ months of
# real accumulated history, a genuine point-in-time backtest becomes
# possible. See pilots/catalog.py's News Catalyst entry.
# ─────────────────────────────────────────────────────────────────────────────

_NEWS_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS news_history (
    symbol      TEXT NOT NULL,
    as_of       TEXT NOT NULL,
    score       REAL,
    source      TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (symbol, as_of)
)
"""

# Same silent-no-op hazard as `_FUNDAMENTALS_HISTORY_INDEX_DROP_DDL` above —
# the DROP must precede the CREATE for the composite index to actually
# replace a pre-existing single-column index of the same name.
_NEWS_HISTORY_INDEX_DROP_DDL = """
DROP INDEX IF EXISTS idx_news_history_symbol
"""

_NEWS_HISTORY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_news_history_symbol
    ON news_history (symbol, as_of DESC)
"""

# Timezone used by resolve_trading_day() -- same ZoneInfo pattern already used
# by execution/risk_gate.py and shared/market_hours.py for RTH detection.
_SENTIMENT_ET = ZoneInfo("America/New_York")
_SENTIMENT_MARKET_CLOSE_HOUR = 16  # 4:00 PM ET

# ─────────────────────────────────────────────────────────────────────────────
# DDL — sentiment_ingestion_audit (Sentiment Pipeline Phase 2)
#
# Per-DOCUMENT audit trail — one row per ingested headline/post, not the daily
# per-symbol aggregate ``news_history`` already stores. Exists so that once
# multi-source ingestion (Phase 3) and credibility scoring (Phase 4) land, the
# raw inputs behind any given cycle's aggregate score are reconstructable for
# a genuine point-in-time backtest later (see ``settings.SENTIMENT_PIT_MIN_MONTHS``).
#
# No FK on symbol: symbol is a free-text dimension (sentiment tracks watched
# symbols, not just held positions), and ``account_positions`` has a
# COMPOSITE PK (snapshot_id, symbol) so ``symbol`` alone would not even be a
# valid FK target.
#
# ``trading_day`` (not just ``as_of``) is the leakage-critical column: any
# document published after the US market close rolls to the NEXT trading day
# (see ``HistoricalStore.resolve_trading_day``) so a 4:01pm ET headline can
# never be aggregated into "today's" close-to-close signal.
# ─────────────────────────────────────────────────────────────────────────────

_SENTIMENT_INGESTION_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS sentiment_ingestion_audit (
    ingest_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of                 TEXT    NOT NULL,
    trading_day           TEXT    NOT NULL,
    symbol                TEXT    NOT NULL,
    source_name           TEXT    NOT NULL,
    author_handle         TEXT,
    text_content          TEXT    NOT NULL,
    raw_sentiment_score   REAL    NOT NULL,
    s_authority           REAL,
    s_humanity            REAL,
    s_verification        REAL,
    credibility_weight    REAL,
    is_bot                INTEGER DEFAULT 0,
    final_weighted_score  REAL    NOT NULL,
    fetched_at            TEXT    NOT NULL,
    verification_method   TEXT    DEFAULT 'placeholder',
    doc_key               TEXT
)
"""

_SENTIMENT_INGESTION_AUDIT_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_sentiment_audit_day_sym
    ON sentiment_ingestion_audit (trading_day, symbol)
"""

_SENTIMENT_INGESTION_AUDIT_ASOF_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_sentiment_audit_asof
    ON sentiment_ingestion_audit (as_of)
"""

# Additive migration for pre-existing databases created before the
# ``verification_method`` column existed (Sentiment Pipeline Phase 2 PR2,
# AI-Assisted Credibility Filtering). Records which method actually produced
# a row's ``s_verification`` value: ``'placeholder'`` (hardcoded 1.0, the
# pre-PR2 and still-default behavior), ``'heuristic'`` (reserved for a future
# non-LLM heuristic), or ``'llm'`` (a real LLMProvider.call_structured
# verdict). Same idempotent ``PRAGMA table_info`` probe as
# ``_migrate_add_report_date_column`` -- a fresh DB's CREATE TABLE already
# includes the column, so this only fires against a legacy DB.
_SENTIMENT_AUDIT_ADD_VERIFICATION_METHOD_DDL = """
ALTER TABLE sentiment_ingestion_audit ADD COLUMN verification_method TEXT DEFAULT 'placeholder'
"""

# Cross-cycle dedup key (2026-11, docs/known_issues/sentiment_audit_duplicate_rows_2026_11.md).
# Every cycle re-fetches the whole SENTIMENT_INGESTION_LOOKBACK_DAYS window, and
# CompositeSentimentSource.fetch_all()'s dedup is per call only, so the same
# document used to be re-inserted every cycle (~45 copies per document on the
# live DB). ``doc_key`` = sha256(source|SYMBOL|as_of|author|text) (see
# HistoricalStore.sentiment_doc_key) under a UNIQUE index, written with INSERT
# OR IGNORE, makes a repeat a no-op. Rows written before this column existed
# keep NULL (SQLite treats NULLs as distinct, so the index builds on a legacy
# table); scripts/dedupe_sentiment_audit.py backfills them and removes copies.
_SENTIMENT_AUDIT_ADD_DOC_KEY_DDL = """
ALTER TABLE sentiment_ingestion_audit ADD COLUMN doc_key TEXT
"""

_SENTIMENT_AUDIT_DOC_KEY_INDEX_DDL = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_sentiment_audit_doc_key
    ON sentiment_ingestion_audit (doc_key)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — rag_indexed_docs (Phase 2 PR3: RAG-Powered Portfolio Contextualizer)
#
# Tracks which sentiment_ingestion_audit rows have already been embedded into
# the embedded FAISS index (data/rag_index.py). Deliberately additive-only —
# it does NOT mutate the PIT-frozen sentiment_ingestion_audit rows themselves
# (no new column on that table, no UPDATE ever issued against it). faiss_row
# is the ID assigned inside the FAISS IndexIDMap (DocumentVectorStore uses
# ingest_id itself as the FAISS id, so faiss_row == ingest_id in practice —
# tracked as its own column so the on-disk FAISS index and this table can be
# reconciled independently of that implementation detail). doc_hash is a
# content hash of text_content, used as a defensive dedup/integrity check.
# ─────────────────────────────────────────────────────────────────────────────

_RAG_INDEXED_DOCS_DDL = """
CREATE TABLE IF NOT EXISTS rag_indexed_docs (
    ingest_id   INTEGER PRIMARY KEY,
    doc_hash    TEXT    NOT NULL,
    faiss_row   INTEGER NOT NULL,
    indexed_at  TEXT    NOT NULL,
    FOREIGN KEY (ingest_id) REFERENCES sentiment_ingestion_audit(ingest_id)
)
"""

_RAG_INDEXED_DOCS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_rag_indexed_docs_indexed_at
    ON rag_indexed_docs (indexed_at)
"""

# Column order for the batch INSERT in save_sentiment_documents().
_SENTIMENT_AUDIT_INSERT_COLS = (
    "as_of, trading_day, symbol, source_name, author_handle, text_content, "
    "raw_sentiment_score, s_authority, s_humanity, s_verification, "
    "credibility_weight, is_bot, final_weighted_score, fetched_at, "
    "verification_method, doc_key"
)

# ─────────────────────────────────────────────────────────────────────────────
# DDL — sentiment_llm_verification_cache (Sentiment Pipeline Phase 2 PR2,
# AI-Assisted Credibility Filtering)
#
# Caches an LLM verification verdict by content hash
# (``signals.credibility._doc_content_hash`` -- sha256 of
# ``source_name|symbol|text_content``) so a repeat document (e.g. one that
# straddles a trading-day roll, or reappears in a later ingestion cycle)
# never pays the LLM cost twice. Deliberately keyed on content alone, NOT
# ``trading_day`` (unlike ``sentiment_ingestion_audit``'s own dedup key) --
# the underlying claim in the text doesn't change when its trading-day
# attribution rolls.
# ─────────────────────────────────────────────────────────────────────────────

_SENTIMENT_LLM_VERIFICATION_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS sentiment_llm_verification_cache (
    doc_hash    TEXT PRIMARY KEY,
    verifiable  INTEGER,
    confidence  REAL,
    cached_at   TEXT NOT NULL
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — sentiment_fetch_coverage (fetched-through marker, 2026-11-24)
#
# Per-(SYMBOL, source_name) contiguous interval [covered_from, covered_to]
# (UTC ISO text) that a coverage-reporting source
# (``SentimentSource.reports_coverage``, today GDELT) fetched COMPLETELY and
# whose documents were archived. Written only by
# ``CompositeSentimentSource.fetch_and_archive`` after the archive write
# succeeded; read once per cycle to decide each source's window. Unlike the
# newest-archived-doc high-water mark it moves when an empty fetch completes
# (a quiet symbol) and does not move past a window a truncated fetch skipped.
# ─────────────────────────────────────────────────────────────────────────────

_SENTIMENT_FETCH_COVERAGE_DDL = """
CREATE TABLE IF NOT EXISTS sentiment_fetch_coverage (
    symbol        TEXT NOT NULL,
    source_name   TEXT NOT NULL,
    covered_from  TEXT NOT NULL,
    covered_to    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (symbol, source_name)
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — finbert_score_cache (FinBERT local batch inference)
#
# Caches a headline's FinBERT (or lexicon-fallback) 3-class softmax score by
# a SHA-256 content hash of the headline text
# (signals.news_catalyst._content_hash), so a headline seen again in a later
# cycle's news lookback window is not re-scored. Deliberately a SEPARATE
# table from sentiment_llm_verification_cache above -- that table caches an
# LLM's credibility VERIFICATION verdict for a social-sentiment document
# (Sentiment Pipeline Phase 2 PR2); this table caches a FinBERT/lexicon
# SENTIMENT score for a news headline (FMP-sourced). Same content-hash
# pattern, unrelated purpose and unrelated callers.
#
# Content-hash, NOT date/cycle-keyed -- and this is NOT a lookahead risk.
# The cached value is a pure, deterministic function of the headline TEXT
# alone (FinBERT/the lexicon have no notion of "when" they were asked to
# score a string): identical text always scores identically regardless of
# which trading cycle reads the cache. A lookahead bug would require a
# cache READ to surface information from a cycle that hasn't happened yet;
# here a cycle can only ever look up a hash for a headline it has ALREADY
# fetched (FMP-sourced) THIS cycle, so there is no channel through
# which a future cycle's headline could leak into an earlier cycle's read.
# See tests/test_news_catalyst.py::TestFinbertScoreCacheLookaheadSafety for
# the explicit proof.
# ─────────────────────────────────────────────────────────────────────────────

_FINBERT_SCORE_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS finbert_score_cache (
    content_hash      TEXT PRIMARY KEY,
    headline_snippet  TEXT,
    positive          REAL,
    neutral           REAL,
    negative          REAL,
    scored_at         TEXT NOT NULL
)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — analyst_history (FORWARD-ARCHIVE ONLY; Financial Modeling Prep)
#
# Same rationale as ``news_history`` above, and for the same reason: FMP serves
# only the *current* analyst consensus. There is no as-of snapshot endpoint on
# the Starter plan, and price targets get REVISED — a target you read today for
# a date six months ago is the post-revision number, not what the market saw.
#
# So: there is NO honest way to backtest a signal built on this table until it
# has accumulated its own real history going forward from whenever this ships.
# That is the whole point of the table existing while the corresponding
# dashboard columns stay diagnostic-only (config.COLUMN_SCHEMA's FMP section):
# after ~6-12+ months of accumulated rows a genuine point-in-time study becomes
# possible, and until then nothing in signals/ or dto_models.py may read it.
#
# ``as_of`` is the cycle's own observation date (when WE saw this consensus),
# NOT any vendor-supplied revision date — the vendor does not publish one, and
# inventing a more precise-looking anchor than we actually have would be worse
# than an honest observation stamp. ``fetched_at`` is the separate wall-clock
# stamp used for the 24h cadence check; the two must never be conflated.
#
# NULL (read back as NaN, never 0.0 — CONSTRAINT #4) for any figure the vendor
# did not report: "no coverage" and "a consensus target of zero" are different
# facts.
#
# The six ``grade_*`` columns (the five raw FMP grade counts and FMP's
# ``consensus`` label, FMP PR 6) follow the SAME forward-archive rule: they are
# taken from the one ``/grades-consensus`` record the daemon already downloads
# for ``grade_score`` (no extra request), stamped with our own observation date,
# never backdated, and never inferred from ``grade_score`` -- a row written
# before the columns existed keeps them NULL. Still nothing in signals/ or
# dto_models.py may read them (tests/test_fmp_pr6_analyst_grade_counts.py).
# ─────────────────────────────────────────────────────────────────────────────

_ANALYST_HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS analyst_history (
    symbol            TEXT NOT NULL,
    as_of             TEXT NOT NULL,
    target_consensus  REAL,
    target_median     REAL,
    target_high       REAL,
    target_low        REAL,
    grade_score       REAL,
    source            TEXT,
    fetched_at        TEXT NOT NULL,
    grade_strong_buy  INTEGER,
    grade_buy         INTEGER,
    grade_hold        INTEGER,
    grade_sell        INTEGER,
    grade_strong_sell INTEGER,
    grade_consensus   TEXT,
    PRIMARY KEY (symbol, as_of)
)
"""

# Columns added after the table first shipped (additive migration; FMP PR 6).
_ANALYST_HISTORY_GRADE_COLUMNS = (
    ("grade_strong_buy", "INTEGER"),
    ("grade_buy", "INTEGER"),
    ("grade_hold", "INTEGER"),
    ("grade_sell", "INTEGER"),
    ("grade_strong_sell", "INTEGER"),
    ("grade_consensus", "TEXT"),
)

_ANALYST_HISTORY_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_analyst_history_symbol
    ON analyst_history (symbol, as_of)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — earnings_events (Financial Modeling Prep earnings calendar + surprises)
#
# Rows may be FUTURE-DATED with NULL actuals, and that is normal and correct:
# a scheduled earnings DATE is publicly announced in advance, so knowing it is
# not lookahead. Knowing the RESULT is. Concretely, the read-side rules any
# consumer must apply (each has a test in the wave-1 feed module):
#
#   1. A row counts as "actual" IFF ``eps_actual IS NOT NULL``. NULL is never
#      to be read as 0.0 — that would turn every unreported quarter into a
#      100%-miss (CONSTRAINT #4).
#   2. A trailing surprise uses only rows with ``event_date <= as_of`` AND
#      ``eps_actual IS NOT NULL`` — BOTH, so a vendor bug that populates an
#      actual on a future row cannot slip through the date filter alone.
#   3. The next scheduled date / days-to-earnings come from
#      ``event_date > as_of``. That is deliberate; do not "fix" it later.
#   4. ``last_updated`` is the vendor's own row-revision stamp and is persisted
#      SPECIFICALLY to make a future point-in-time replay possible.
#
# Honest limitation on (4): it is an IMPERFECT defense, not a PIT guarantee. A
# row the vendor backfills with an actual while leaving ``last_updated`` stale
# defeats it entirely, and we cannot detect that from our side. Say so rather
# than claiming this table is point-in-time safe — it is not.
#
# PK is ``(symbol, event_date)`` so a re-fetch upgrades a scheduled row in
# place once the result lands, rather than accumulating two rows for one event.
# ─────────────────────────────────────────────────────────────────────────────

_EARNINGS_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS earnings_events (
    symbol             TEXT NOT NULL,
    event_date         TEXT NOT NULL,
    eps_actual         REAL,
    eps_estimated      REAL,
    revenue_actual     REAL,
    revenue_estimated  REAL,
    last_updated       TEXT,
    source             TEXT,
    fetched_at         TEXT NOT NULL,
    PRIMARY KEY (symbol, event_date)
)
"""

_EARNINGS_EVENTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_earnings_events_symbol_date
    ON earnings_events (symbol, event_date)
"""

# ─────────────────────────────────────────────────────────────────────────────
# DDL — insider_stats (Financial Modeling Prep /insider-trading/statistics)
#
# Quarterly aggregates of Form 4 insider transactions, keyed
# ``(symbol, year, quarter)``.
#
# The leakage trap here is NOT the date filter — it is that a quarter's
# aggregate KEEPS CHANGING after the quarter ends, because Form 4s continue to
# land (late filings, amendments) for weeks afterwards. Reading the most recent
# quarter therefore reads a number that did not exist in that form at the time,
# and would not have existed for a backtest positioned then.
#
# Consumers must therefore apply a MINIMUM-LAG filter — only consume a quarter
# that ended at least ``settings.FMP_INSIDER_MIN_LAG_DAYS`` (default 45) days
# ago — rather than simply taking ``MAX(year, quarter)``. That 45 is a
# deliberate conservative judgment call, not a constant derived from any SEC
# rule; it is documented as such in settings.py.
#
# NULL (→ NaN, never 0.0) for any unreported figure — CONSTRAINT #4.
# ─────────────────────────────────────────────────────────────────────────────

_INSIDER_STATS_DDL = """
CREATE TABLE IF NOT EXISTS insider_stats (
    symbol                  TEXT    NOT NULL,
    year                    INTEGER NOT NULL,
    quarter                 INTEGER NOT NULL,
    acquired_transactions   INTEGER,
    disposed_transactions   INTEGER,
    acquired_disposed_ratio REAL,
    total_acquired          REAL,
    total_disposed          REAL,
    total_purchases         INTEGER,
    total_sales             INTEGER,
    source                  TEXT,
    fetched_at              TEXT    NOT NULL,
    cik                     TEXT,
    PRIMARY KEY (symbol, year, quarter)
)
"""

# A DB created before ``cik`` was stored: added in place on first connect by
# ``_migrate_add_insider_cik_column`` (a fresh DB's CREATE TABLE has it).
_INSIDER_STATS_ADD_CIK_DDL = "ALTER TABLE insider_stats ADD COLUMN cik TEXT"

_INSIDER_STATS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_insider_stats_symbol_period
    ON insider_stats (symbol, year, quarter)
"""

# Append-only version history of ``insider_stats`` (NOT in COLUMN_SCHEMA).
# ``upsert_insider_stats`` is INSERT OR REPLACE, so a vendor restatement would
# overwrite our row with no trace. This table gets one row whenever a fetched
# row is NEW or DIFFERS from the stored one, stamped with OUR UTC
# ``observed_at``, so FMP's restatement rate becomes measurable.
# ``change_kind``: ``new`` (first sighting), ``restated`` (values changed) or
# ``baseline`` (a stored row that predates this table, captured the first time
# it is restated, ``observed_at`` = its original ``fetched_at``). Rows are
# never updated or deleted, including by ``prune_insider_junk``.
_INSIDER_STATS_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS insider_stats_versions (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol                  TEXT    NOT NULL,
    year                    INTEGER NOT NULL,
    quarter                 INTEGER NOT NULL,
    change_kind             TEXT    NOT NULL,
    acquired_transactions   INTEGER,
    disposed_transactions   INTEGER,
    acquired_disposed_ratio REAL,
    total_acquired          REAL,
    total_disposed          REAL,
    total_purchases         INTEGER,
    total_sales             INTEGER,
    cik                     TEXT,
    source                  TEXT,
    observed_at             TEXT    NOT NULL
)
"""

_INSIDER_STATS_VERSIONS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_insider_stats_versions_key
    ON insider_stats_versions (symbol, year, quarter, observed_at)
"""

# Value columns a restatement is measured on (cik is handled separately).
_INSIDER_VALUE_COLS = (
    "acquired_transactions", "disposed_transactions", "acquired_disposed_ratio",
    "total_acquired", "total_disposed", "total_purchases", "total_sales",
)

# Earliest year a real FMP quarter can carry (Form 4 e-filing starts 2003; the
# live table has ~270 rows before 2000). Year 0 / year 24 rows are vendor junk.
_INSIDER_MIN_PLAUSIBLE_YEAR = 1990

_INSIDER_SENTINEL_SOURCE = "fmp-no-data"

# ─────────────────────────────────────────────────────────────────────────────
# DDL — sector_snapshots (FMP sector-PE + sector-performance snapshots)
#
# The one genuinely point-in-time new feed in this series: both FMP endpoints
# behind it are DATE-PARAMETERIZED, so a dated request returns that date's
# figures rather than today's. Consumers must always use the dated form, and
# ``date`` here is the SOURCE's own snapshot date (part of the PK), never the
# fetch time — ``fetched_at`` is the separate wall-clock stamp.
#
# Because of that, this is also the only one of the four new feeds that is a
# plausible future signal candidate. It is still diagnostic-only in v1: it has
# no accumulated history yet either, and "could be backtested in principle"
# is not the same as "has been".
#
# Keyed by sector NAME (the 11-name GICS-style taxonomy shared with
# data/sector_descriptions.yaml), not by symbol — this is 2 requests per cycle
# for the whole universe, which is why it carries its own settings gate
# separate from the per-symbol insider feed.
# ─────────────────────────────────────────────────────────────────────────────

_SECTOR_SNAPSHOTS_DDL = """
CREATE TABLE IF NOT EXISTS sector_snapshots (
    sector      TEXT NOT NULL,
    date        TEXT NOT NULL,
    pe          REAL,
    change_pct  REAL,
    source      TEXT,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (sector, date)
)
"""

_SECTOR_SNAPSHOTS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_sector_snapshots_date
    ON sector_snapshots (date)
"""

# ─────────────────────────────────────────────────────────────────────────────
# schema_version -- a single-row stamp for this DB file's schema shape.
#
# `_ensure_tables()`'s per-table `_migrate_*` helpers are all ADDITIVE
# (`ALTER TABLE ADD COLUMN`, guarded by `PRAGMA table_info`) and are safe to
# run unconditionally against any older DB -- that is what keeps this class
# working across upgrades without a version check today. `schema_version`
# does not replace that; it exists for the failure mode additive migration
# can't self-detect: a DB file written by a NEWER build of this codebase (a
# column renamed/removed, a type changed, a table restructured) being opened
# by an OLDER build, which would otherwise read back whatever plain SQLite
# happens to return -- silently wrong values, not an error. On mismatch this
# only WARNS (never raises): per this module's CONSTRAINT #6 dead-letter
# posture, a version stamp is a diagnostic signal for the operator, not a
# gate that should take down the pipeline.
# ─────────────────────────────────────────────────────────────────────────────

CURRENT_SCHEMA_VERSION = 1

# (db_path, db_version) pairs already warned about as NEWER in this process.
# HistoricalStore is constructed per call site (thousands of times a day in
# the daemon), so an unthrottled warning floods the log with one identical
# line per construction. The stamp cannot change without a restart-worthy
# event, so once per process per (DB, version) carries all the signal.
_NEWER_SCHEMA_WARNED: set = set()
_NEWER_SCHEMA_WARNED_LOCK = threading.Lock()

# File DBs whose schema this process already ensured. HistoricalStore() is
# built ~100 times a cycle, and each construction replayed ~40 DDL statements,
# including a DROP + CREATE of two indexes, as write transactions on the shared
# live DB (review 2026-11-23). In-memory DBs are never memoized: each
# connection to one is a new, empty database.
_ENSURED_DB_PATHS: set = set()
_ENSURED_DB_PATHS_LOCK = threading.Lock()


# One SQLAlchemy engine per (file DB URL, readonly) per process. Building a
# new engine for each of the ~100 HistoricalStore() constructions a cycle was
# pure overhead (review 2026-11-23). File SQLite engines use NullPool, so a
# shared engine holds no connection between calls. In-memory DBs keep a fresh
# engine each time (each one is its own database).
_ENGINES: Dict[Tuple[str, bool], Any] = {}
_ENGINES_LOCK = threading.Lock()


def _engine_for(db_url: str, readonly: bool) -> Any:
    from db_config import create_db_engine, create_readonly_db_engine

    factory = create_readonly_db_engine if readonly else create_db_engine
    if _is_memory_db(db_url):
        return factory(db_url)
    key = (db_url, bool(readonly))
    with _ENGINES_LOCK:
        engine = _ENGINES.get(key)
        if engine is None:
            engine = factory(db_url)
            _ENGINES[key] = engine
        return engine


def reset_schema_ensure_cache() -> None:
    """Forget which DBs had their schema ensured, so the next construction
    runs the DDL and migrations again (tests simulating a fresh process; or
    after a DB file is replaced on disk while the process runs)."""
    with _ENSURED_DB_PATHS_LOCK:
        _ENSURED_DB_PATHS.clear()
    with _ENGINES_LOCK:
        _ENGINES.clear()
    # A new DB has not been deep-checked either (br005's per-day deferral keys).
    with _FROZEN_WARNED_LOCK:
        for key in [k for k in _FROZEN_WARNED if k and k[0] == "deep_scale_check"]:
            _FROZEN_WARNED.discard(key)


def _is_memory_db(db_path: str) -> bool:
    p = str(db_path)
    return p in ("", ":memory:") or ":memory:" in p or "mode=memory" in p

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    version    INTEGER NOT NULL,
    updated_at TEXT    NOT NULL
)
"""

# One-time DATA migrations (value rewrites, not schema shape). Additive
# `_migrate_*` DDL helpers self-detect via `PRAGMA table_info`; a value
# rewrite cannot (a row looks the same before and after), so each one records
# its name here once applied and never runs again -- the marker row and the
# rewrite commit in ONE transaction, so a crash leaves neither.
_DATA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS data_migrations (
    name       TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
)
"""

# data/edgar_fundamentals.py::compute_pit_ratios stored debt_to_equity as
# (debt / equity) * 100 until 2026-11-18, while the live writer
# (_raw_to_typed_fundamentals) stores the plain ratio (1.5). This divides the
# existing source='edgar' rows (typed column AND the raw_json copy) by 100.
_EDGAR_DE_RATIO_MIGRATION = "2026_11_18_edgar_debt_to_equity_plain_ratio"

# Column order returned by SELECT for price_bars reconstruction.
_SELECT_COLS = "open, high, low, close, adj_close, volume"

# The public DataFrame column names — must match DataEngine.fetch_technical_raw().
_DF_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]

# ``DataFrame.attrs`` key ``get_bars()`` sets when it had to serve DB rows that
# are known to be behind: a top-up was due and at least one COMPLETED NYSE
# session is still missing after it (the provider failed, returned nothing, or
# returned no bar for that session), or an adjustment drift re-backfill failed. The value is the ISO date (``YYYY-MM-DD``) of the
# last bar returned. Absent means the frame is as current as the store could
# make it. The pipeline reads this exact key — do not rename it.
STALE_BARS_ATTR = "stale_last_bar_date"

# ``DataFrame.attrs`` key ``get_bars()`` sets when the DB-served frame's last
# bar is a MID-SESSION snapshot served after its day closed: the bar was stored
# before the final cutoff (``_bar_was_final`` is False for its stored
# ``fetched_at``) and no post-cutoff refresh succeeded (the provider failed, or
# the store is readonly). The price is real but not final (the close/volume can
# still differ). The value is the ISO date of that last bar. Disclosure only:
# it is NOT stale (no session is missing), so it never trips the all-bars-stale
# synthetic gate. The pipeline reads this exact key -- do not rename it.
PARTIAL_BAR_ATTR = "partial_last_bar_date"

# ``DataFrame.attrs`` key ``data/market_data.py``'s FMP bars chain sets when it
# replaced a FROZEN FMP daily frame (more than two completed NYSE sessions
# behind) with a strictly fresher yfinance frame, WHOLE, for that one call.
# The value is a dict: ``primary_source``, ``primary_last_bar_date``,
# ``served_last_bar_date``. Such a frame is SERVED but NEVER written to
# ``price_bars`` (keyed on (symbol, date)): it is on yfinance's adjustment
# scale, so storing it next to FMP-scale rows would recreate the
# old-scale/new-scale splice PR #1185 removed. ``_write_bars`` refuses it.
SUBSTITUTED_BARS_ATTR = "stale_primary_substitute"

#: Completed NYSE sessions the primary bars vendor's last bar may lag before
#: ``HistoricalStore`` raises an operator alert (once per symbol per ET day,
#: ``observability/daily_alert_guard.py``). Substitution itself starts at > 2
#: sessions; this escalates a frame that has stayed frozen for about a week
#: (ET's FMP bars froze at 2026-11-11 and were substituted every cycle with
#: no escalation). Measured from the vendor's own last bar, so the count
#: survives daemon restarts. Observability only: what is served or stored is
#: unchanged.
_FROZEN_PRIMARY_ALERT_SESSIONS = 5
# (symbol, ET date) pairs already logged at WARNING in this process.
_FROZEN_WARNED: set = set()
_FROZEN_WARNED_LOCK = threading.Lock()

# ``DataFrame.attrs`` key a bars provider sets to name the backend that actually
# served the frame (``data/market_data.py`` sets ``FMPProvider.SOURCE`` /
# ``YFinanceProvider.SOURCE``). Stored as ``price_bars.source``.
_BARS_SOURCE_ATTR = "source"

# ``DataFrame.attrs`` keys ``CompositeProvider``'s FMP bars chain sets on every
# frame it returns (PR 1b, 2026-12-01;
# ``docs/known_issues/price_bars_unmarked_fallback_frames_2026_12.md``):
#: the chain's PRIMARY bars backend (``FMPProvider.SOURCE`` = ``"fmp"``).
BARS_PRIMARY_ATTR = "bars_primary"
#: why the chain moved past the primary, set only on a frame another backend
#: served: ``no_data`` (FMP answered a literal empty list), ``value_refused``
#: (the request's symbol is latched as outside the plan, a ``dead_param_value``
#: skip such as ``^VIX``), ``outage`` (rate limit, quota, 5xx, transport or an
#: open cooldown), ``frozen`` (FMP's frame stopped updating) or ``error``
#: (anything else, including a malformed payload).
PRIMARY_SKIP_ATTR = "primary_skip"
#: The only skip causes whose fallback frame ``price_bars`` may store: FMP has
#: nothing for the symbol, so there is no FMP scale for the fallback's rows to
#: be spliced onto. Every other non-primary frame is served and never stored.
STORABLE_PRIMARY_SKIPS: frozenset = frozenset({"no_data", "value_refused"})

#: How long an unstored fallback frame (a substitute, or a non-primary frame
#: under the rule above) is re-served for the symbol, for any window it covers,
#: before the store asks the provider again. During an FMP outage each symbol
#: then costs at most one small top-up per hourly cycle instead of one per
#: call. 55 minutes: shorter than the daemon's hourly cycle, so every cycle
#: still retries the primary once. A fixed algorithm constant, not a setting.
_FALLBACK_FRAME_CACHE_TTL_SECONDS = 55 * 60
#: How long a served fallback frame is KEPT for reuse after it stops being
#: fresh (FMP PR 4): the next cycle's small top-up, when it comes from the same
#: vendor and agrees with the kept frame on their common dates, is spliced on
#: instead of re-requesting the caller's whole window. A fixed constant.
_FALLBACK_FRAME_REUSE_SECONDS = 24 * 3600
# SYMBOL -> (epoch seconds stored, covers_from "YYYY-MM-DD", frame): ONE entry
# per symbol holding the window it was fetched for, served for any narrower
# window. Process-global and RESETTABLE in tests/_process_global_caches.py.
_FALLBACK_FRAME_CACHE: Dict[str, Tuple[float, str, pd.DataFrame]] = {}
_FALLBACK_FRAME_CACHE_LOCK = threading.Lock()
# Readonly stores (API / pilots readers, FMP PR 4): SYMBOL -> (epoch seconds
# stored, the DB's last stored bar date or None, kind, frame, covers_from).
# kind "tail" = rows fetched past the stored history, merged onto a fresh DB
# read for any window; kind "whole" = a whole-window frame served alone for
# any window it covers. Valid for _FALLBACK_FRAME_CACHE_TTL_SECONDS and only
# while the DB's last bar is unchanged. RESETTABLE in the test registry.
_READONLY_TAIL_CACHE: Dict[str, Tuple[float, Optional[str], str, pd.DataFrame, Optional[str]]] = {}
_READONLY_TAIL_CACHE_LOCK = threading.Lock()

# ET wall time from which a daily bar fetched on its own date counts as FINAL.
# The regular session closes at 16:00 ET; vendors keep revising the day's
# close/volume while the closing auction prints and consolidated volume
# settles, so a 16:05 fetch can still carry an unsettled bar. 30 minutes of
# margin. (On an early-close day this only costs one extra small refresh.)
_BAR_FINAL_CUTOFF_ET = (16, 30)
# NYSE regular-session open (ET): before it, today has no bar at all.
_SESSION_OPEN_ET = (9, 30)

# Relative Close gap, on a date both the stored history and a fresh top-up
# cover, above which the vendor is taken to have re-adjusted its history (a
# split or an ex-dividend rescales every earlier price). Same-convention
# vendors agree within 1e-4 (scripts/verify_fmp_bars.py's gate); a typical
# quarterly dividend shifts earlier adjusted closes by 1e-3..1e-2 and a split
# by 0.5+. Any gap above this triggers a full re-backfill.
_ADJUSTMENT_DRIFT_TOLERANCE = 5e-4

# Absolute Close gap a mismatch must ALSO exceed: half a cent, the most that
# 2-decimal price rounding can move a close. Keeps rounding noise on sub-$10
# names from forcing a re-backfill; above $10 the relative tolerance binds.
_ADJUSTMENT_DRIFT_ABS_FLOOR = 0.005

# Bars requested to refresh a last stored bar that was still in progress when
# it was stored (same size as the minimum incremental top-up).
_PARTIAL_BAR_REFRESH_BARS = 7

# Version of the one-time deep scale check (``price_bars_scale_check``). A
# symbol whose recorded version is below this gets one deep check on its next
# write-mode top-up: the fetch covers its WHOLE stored history instead of the
# last few days, so an old split/dividend splice that the short top-up window
# cannot see (histories stored before the adjustment-drift check existed) is
# found and repaired. Bump it to force every symbol to be re-checked after a
# future adjustment-convention change (e.g. a new FMP_BARS_ADJUSTMENT value).
_SCALE_CHECK_VERSION = 1

# Extra bars requested on top of the stored history's session span for the
# deep scale check (absorbs calendar disagreements between us and the vendor).
_SCALE_CHECK_MARGIN_BARS = 5

# Empty DataFrame returned on total failure — correct schema, zero rows.
_EMPTY_HISTORY_DF = pd.DataFrame(
    columns=["fetched_at", "buying_power", "total_equity", "total_dividends"]
)


class HistoricalStore:
    """Persistent OHLCV bar cache and account snapshot store.

    Parameters
    ----------
    db_path:
        Path (or ``sqlite://``/``postgresql://`` URL) to the database. When
        omitted (``None``, the default), resolved via
        ``db_config.resolve_database_url()`` -- the same
        ``settings.LOCAL_DATA_ROOT``-anchored default every sibling store
        (``data/paper_account_store.py``, ``transactions_store.py``) uses,
        rather than a CWD-relative ``"quant_platform.db"`` literal.
    readonly:
        When True, builds a DATABASE-LEVEL read-only engine
        (``db_config.create_readonly_db_engine``) and skips ``_ensure_tables()``
        (DDL is itself a write, and would raise on every construction). A
        readonly instance therefore assumes the schema already exists — true in
        practice once any write-mode store has run once, which happens before
        any read-only consumer (a GUI panel, an API endpoint) is reachable. If
        the schema genuinely doesn't exist yet, reads degrade to their normal
        empty-sentinel dead-letter behavior (CONSTRAINT #6) exactly as they
        would against an existing-but-empty table — this is not a new failure
        mode, just a different reason for the same outcome. Calling a write
        method (e.g. ``save_account_snapshot``) on a readonly instance raises
        at the DB level (CONSTRAINT #4 — never silently no-op a write).
    """

    def __init__(self, db_path: Optional[str] = None, *, readonly: bool = False) -> None:
        if db_path is None:
            db_path = resolve_database_url()
        self._db_path = db_path
        self._readonly = readonly
        if "://" not in db_path:
            db_url = f"sqlite:///{os.path.abspath(db_path)}"
        else:
            db_url = db_path

        from sqlalchemy.orm import sessionmaker
        self.engine = _engine_for(db_url, readonly)
        self.Session = sessionmaker(bind=self.engine)
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        # get_macro(): series id -> monotonic time of the last top-up that ran
        # and still left that series with no rows (unknown id, or an optional
        # series FRED keeps failing). Bounds the full-FRED refetch to once per
        # MACRO_REFRESH_HOURS per id instead of once per call. Own lock: the
        # top-up itself runs outside it.
        self._macro_empty_topup_at: Dict[str, float] = {}
        self._macro_empty_lock = threading.Lock()
        if not readonly:
            self._ensure_tables()

    # ─────────────────────────────────────────────────────────────────────────
    def _check_mock_connection(self) -> None:
        """Helper to detect if sqlite3.connect has been patched/mocked to simulate a connection error."""
        import sqlite3
        if hasattr(sqlite3.connect, "side_effect") and sqlite3.connect.side_effect is not None:
            sqlite3.connect(self._db_path)

    def _new_connection(self) -> tuple[Any, sqlite3.Connection]:
        """Open a fresh sqlite connection via the SQLAlchemy engine, returning both the proxy and raw connection."""
        self._check_mock_connection()
        from db_config import get_dbapi_connection
        raw_conn = self.engine.raw_connection()
        dbapi_conn = get_dbapi_connection(raw_conn)
        return raw_conn, dbapi_conn

    def _get_conn(self) -> sqlite3.Connection:
        """Return the cached connection, opening it lazily on first use.

        Callers MUST hold ``self._lock``. Opening lazily (not in ``__init__``)
        preserves the dead-letter contract exercised by the test-suite's
        ``patch("sqlite3.connect", side_effect=OperationalError)`` cases: the
        connect still happens inside a data method's try/except, so a connect
        failure degrades to the documented empty sentinel instead of a valid
        cached handle silently masking the injected error.
        """
        self._check_mock_connection()
        if self._conn is None:
            self._raw_conn, self._conn = self._new_connection()
        return self._conn

    def _safe_rollback(self) -> None:
        """Best-effort rollback of the shared connection after a failed write.

        The old per-call ``with self._connect()`` context manager rolled back
        on error before discarding the connection; the shared connection is
        long-lived, so a failed write must be rolled back explicitly to avoid a
        dangling transaction on the reused handle. Never raises.
        """
        try:
            if self._conn is not None:
                self._conn.rollback()
        except Exception:
            pass

    def _ensure_tables(self) -> None:
        """Create/migrate the schema, once per process per file DB (see
        ``_ENSURED_DB_PATHS``). A failed attempt is not remembered, so the
        next construction retries it."""
        key = os.path.abspath(self._db_path) if "://" not in self._db_path else self._db_path
        memo = not _is_memory_db(self._db_path)
        if memo:
            with _ENSURED_DB_PATHS_LOCK:
                if key in _ENSURED_DB_PATHS:
                    return
        if self._ensure_tables_once() and memo:
            with _ENSURED_DB_PATHS_LOCK:
                _ENSURED_DB_PATHS.add(key)

    def _ensure_tables_once(self) -> bool:
        """The schema DDL + migrations. True when every statement ran."""
        try:
            # Short-lived connection (closed immediately): construction must not
            # pin a live cached connection to ``_db_path`` — the cached handle is
            # opened lazily by the first real data-method call so error-injection
            # tests that swap ``sqlite3.connect`` after construction still fire.
            raw_conn, conn = self._new_connection()
            try:
                conn.execute(_PRICE_BARS_DDL)
                conn.execute(_PRICE_BARS_INDEX_DDL)
                conn.execute(_PRICE_BARS_SCALE_CHECK_DDL)
                conn.execute(_ACCOUNT_SNAPSHOTS_DDL)
                conn.execute(_ACCOUNT_SNAPSHOTS_INDEX_DDL)
                conn.execute(_ACCOUNT_POSITIONS_DDL)
                conn.execute(_FUNDAMENTALS_HISTORY_DDL)
                conn.execute(_FUNDAMENTALS_HISTORY_INDEX_DROP_DDL)
                conn.execute(_FUNDAMENTALS_HISTORY_INDEX_DDL)
                conn.execute(_MACRO_HISTORY_DDL)
                conn.execute(_MACRO_HISTORY_INDEX_DDL)
                conn.execute(_NEWS_HISTORY_DDL)
                conn.execute(_NEWS_HISTORY_INDEX_DROP_DDL)
                conn.execute(_NEWS_HISTORY_INDEX_DDL)
                conn.execute(_SENTIMENT_INGESTION_AUDIT_DDL)
                conn.execute(_SENTIMENT_INGESTION_AUDIT_INDEX_DDL)
                conn.execute(_SENTIMENT_INGESTION_AUDIT_ASOF_INDEX_DDL)
                conn.execute(_SENTIMENT_LLM_VERIFICATION_CACHE_DDL)
                conn.execute(_SENTIMENT_FETCH_COVERAGE_DDL)
                conn.execute(_FINBERT_SCORE_CACHE_DDL)
                conn.execute(_RAG_INDEXED_DOCS_DDL)
                conn.execute(_RAG_INDEXED_DOCS_INDEX_DDL)
                # FMP feed tables (analyst / earnings / insider / sector).
                # Purely additive CREATE TABLE IF NOT EXISTS — no
                # CURRENT_SCHEMA_VERSION bump needed (see that constant's
                # comment: additive DDL is the documented upgrade mechanism,
                # and the stamp exists only for the drift additive migration
                # cannot self-detect).
                conn.execute(_ANALYST_HISTORY_DDL)
                conn.execute(_ANALYST_HISTORY_INDEX_DDL)
                conn.execute(_EARNINGS_EVENTS_DDL)
                conn.execute(_EARNINGS_EVENTS_INDEX_DDL)
                conn.execute(_INSIDER_STATS_DDL)
                conn.execute(_INSIDER_STATS_INDEX_DDL)
                conn.execute(_INSIDER_STATS_VERSIONS_DDL)
                conn.execute(_INSIDER_STATS_VERSIONS_INDEX_DDL)
                conn.execute(_SECTOR_SNAPSHOTS_DDL)
                conn.execute(_SECTOR_SNAPSHOTS_INDEX_DDL)
                conn.execute(_SCHEMA_VERSION_DDL)
                conn.execute(_DATA_MIGRATIONS_DDL)
                conn.commit()
                self._migrate_add_report_date_column(conn)
                cik_ok = self._migrate_add_insider_cik_column(conn)
                self._migrate_add_analyst_grade_columns(conn)
                self._migrate_add_verification_method_column(conn)
                self._migrate_add_sentiment_doc_key(conn)
                self._migrate_edgar_debt_to_equity_to_ratio(conn)
                self._ensure_schema_version(conn)
            finally:
                raw_conn.close()
            return cik_ok
        except Exception as exc:
            logger.warning("HistoricalStore._ensure_tables failed: %s", exc)
            return False

    def _ensure_schema_version(self, conn: sqlite3.Connection) -> None:
        """Stamp/verify the ``schema_version`` row. See the DDL comment above
        for what this is (and is not) a guard against. Never raises."""
        try:
            row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            now_ts = self._now_utc_iso()
            if row is None:
                conn.execute(
                    "INSERT INTO schema_version (id, version, updated_at) VALUES (1, ?, ?)",
                    (CURRENT_SCHEMA_VERSION, now_ts),
                )
                conn.commit()
                logger.info("HistoricalStore: stamped schema_version=%d.", CURRENT_SCHEMA_VERSION)
                return

            db_version = row[0]
            if db_version < CURRENT_SCHEMA_VERSION:
                conn.execute(
                    "UPDATE schema_version SET version = ?, updated_at = ? WHERE id = 1",
                    (CURRENT_SCHEMA_VERSION, now_ts),
                )
                conn.commit()
                logger.info(
                    "HistoricalStore: schema_version bumped %d -> %d.",
                    db_version, CURRENT_SCHEMA_VERSION,
                )
            elif db_version > CURRENT_SCHEMA_VERSION:
                key = (self._db_path, db_version)
                with _NEWER_SCHEMA_WARNED_LOCK:
                    first = key not in _NEWER_SCHEMA_WARNED
                    _NEWER_SCHEMA_WARNED.add(key)
                logger.log(
                    logging.WARNING if first else logging.DEBUG,
                    "HistoricalStore: %s schema_version=%d is NEWER than "
                    "this build's CURRENT_SCHEMA_VERSION=%d. This DB was written by a "
                    "newer version of this codebase; reads against it from this older "
                    "build may silently return wrong values instead of an error. "
                    "Update this checkout before trusting cached reads. "
                    "(Logged once per process.)",
                    self._db_path, db_version, CURRENT_SCHEMA_VERSION,
                )
        except Exception as exc:
            logger.warning("HistoricalStore._ensure_schema_version failed: %s", exc)

    def get_schema_version(self) -> Optional[int]:
        """Return the DB file's stamped ``schema_version``, or ``None`` if unset
        (a DB created before this stamp existed, or an empty/fresh DB whose
        ``_ensure_tables()`` hasn't run yet)."""
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
            return int(row[0]) if row is not None else None
        except Exception as exc:
            logger.warning("HistoricalStore.get_schema_version failed: %s", exc)
            return None

    def _migrate_add_report_date_column(self, conn: sqlite3.Connection) -> None:
        """Additive migration: add ``fundamentals_history.report_date`` to a
        pre-existing DB that predates the PIT fundamentals audit column.

        Idempotent — probes ``PRAGMA table_info`` first so a fresh DB (whose
        ``CREATE TABLE`` already includes ``report_date``) never attempts a
        duplicate ``ALTER TABLE``. Never raises (CONSTRAINT #6): a failed
        migration just means ``report_date`` stays unavailable and PIT
        audits fall back to parsing ``raw_json`` directly.
        """
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(fundamentals_history)").fetchall()}
            if "report_date" not in cols:
                conn.execute(_FUNDAMENTALS_HISTORY_ADD_REPORT_DATE_DDL)
                conn.commit()
                logger.info(
                    "HistoricalStore: migrated fundamentals_history — added report_date column."
                )
        except Exception as exc:
            logger.warning(
                "HistoricalStore._migrate_add_report_date_column failed (non-fatal): %s", exc
            )

    def _migrate_add_insider_cik_column(self, conn: sqlite3.Connection) -> bool:
        """Additive migration: add ``insider_stats.cik`` to a pre-existing DB.

        Idempotent (probes ``PRAGMA table_info`` first; a fresh DB's CREATE
        TABLE already has it). Never raises (CONSTRAINT #6): a failed
        migration leaves ``cik`` unavailable and every other column intact,
        but ``upsert_insider_stats`` would then fail on its ``cik`` write, so
        the failure is logged loudly and returned as False: ``_ensure_tables``
        then does not memoise the schema, and the next construction retries.
        Returns True when the column exists.
        """
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(insider_stats)").fetchall()}
            if "cik" not in cols:
                conn.execute(_INSIDER_STATS_ADD_CIK_DDL)
                conn.commit()
                logger.info("HistoricalStore: migrated insider_stats -- added cik column.")
            return True
        except Exception as exc:
            logger.warning(
                "HistoricalStore._migrate_add_insider_cik_column failed (non-fatal): %s", exc
            )
            return False

    # Lazy re-migration of analyst_history's grade columns (per DB URL, shared by
    # every store instance in the process): _ensure_tables memoises the schema,
    # so a "database is locked" ALTER at construction would otherwise never be
    # retried until the daemon restarts. upsert_analyst_snapshot retries it at
    # most once per interval; the drop of the counts is logged once per DB.
    _GRADE_MIGRATION_RETRY_SECONDS = 300.0
    _grade_migration_retry_at: Dict[str, float] = {}
    _grade_counts_drop_logged: set = set()

    def _retry_analyst_grade_migration(self, conn: Any) -> bool:
        """Try the grade-column migration again (bounded); True when the columns
        are present afterwards. Never raises."""
        key = str(getattr(self.engine, "url", "") or id(self))
        now = time.monotonic()
        if now < self._grade_migration_retry_at.get(key, 0.0):
            return False
        self._grade_migration_retry_at[key] = now + self._GRADE_MIGRATION_RETRY_SECONDS
        self._migrate_add_analyst_grade_columns(conn)
        try:
            return self._analyst_grade_columns_present(conn)
        except Exception:  # noqa: BLE001
            return False

    def _migrate_add_analyst_grade_columns(self, conn: sqlite3.Connection) -> None:
        """Additive migration: add the six ``analyst_history.grade_*`` columns
        (raw grade counts + FMP consensus label) to a DB whose table predates
        them. Idempotent (``PRAGMA table_info`` first) and never raises
        (CONSTRAINT #6): a failed migration leaves the columns absent;
        ``upsert_analyst_snapshot`` retries it (bounded) and meanwhile falls
        back to the legacy column set.
        """
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(analyst_history)").fetchall()}
            added = False
            for name, sql_type in _ANALYST_HISTORY_GRADE_COLUMNS:
                if name not in cols:
                    conn.execute(f"ALTER TABLE analyst_history ADD COLUMN {name} {sql_type}")  # nosec B608
                    added = True
            if added:
                conn.commit()
                logger.info("HistoricalStore: migrated analyst_history — added grade count columns.")
        except Exception as exc:
            logger.warning(
                "HistoricalStore._migrate_add_analyst_grade_columns failed (non-fatal): %s", exc
            )

    def _migrate_add_verification_method_column(self, conn: sqlite3.Connection) -> None:
        """Additive migration: add ``sentiment_ingestion_audit.verification_method``
        to a pre-existing DB that predates AI-Assisted Credibility Filtering
        (Sentiment Pipeline Phase 2 PR2).

        Idempotent — probes ``PRAGMA table_info`` first so a fresh DB (whose
        ``CREATE TABLE`` already includes ``verification_method``) never
        attempts a duplicate ``ALTER TABLE``. Never raises (CONSTRAINT #6): a
        failed migration just means historical rows can't be distinguished
        by verification method — they still read back with whatever
        ``s_verification`` value they were written with.
        """
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)").fetchall()}
            if "verification_method" not in cols:
                conn.execute(_SENTIMENT_AUDIT_ADD_VERIFICATION_METHOD_DDL)
                conn.commit()
                logger.info(
                    "HistoricalStore: migrated sentiment_ingestion_audit — added verification_method column."
                )
        except Exception as exc:
            logger.warning(
                "HistoricalStore._migrate_add_verification_method_column failed (non-fatal): %s", exc
            )

    def _migrate_add_sentiment_doc_key(self, conn: sqlite3.Connection) -> None:
        """Additive migration: add ``sentiment_ingestion_audit.doc_key`` and its
        UNIQUE index (cross-cycle dedup; see the DDL comment). Idempotent and
        never raises (CONSTRAINT #6): if it fails, inserts still work, they
        just are not deduplicated across cycles."""
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)").fetchall()}
            if "doc_key" not in cols:
                conn.execute(_SENTIMENT_AUDIT_ADD_DOC_KEY_DDL)
                logger.info("HistoricalStore: migrated sentiment_ingestion_audit — added doc_key column.")
            conn.execute(_SENTIMENT_AUDIT_DOC_KEY_INDEX_DDL)
            conn.commit()
        except Exception as exc:
            logger.warning(
                "HistoricalStore._migrate_add_sentiment_doc_key failed (non-fatal): %s", exc
            )

    def _migrate_edgar_debt_to_equity_to_ratio(self, conn: sqlite3.Connection) -> None:
        """One-time data migration: divide ``source='edgar'``
        ``fundamentals_history.debt_to_equity`` (and the same key inside that
        row's ``raw_json``) by 100, converting the old ``(debt/equity)*100``
        EDGAR convention to the plain ratio every other writer stores.

        Idempotent and safe to run twice or from two processes at once: a
        cheap read of the ``data_migrations`` marker skips it on every
        construction after the first; otherwise ``BEGIN IMMEDIATE`` takes the
        write lock, ``INSERT OR IGNORE`` of the marker decides (a second
        process blocked on the lock finds the marker already there and does
        nothing), and the marker and the rewrite commit together. Never raises
        (CONSTRAINT #6): a failure rolls back both, leaving the rows and the
        marker untouched for the next startup to retry.
        """
        try:
            done = conn.execute(
                "SELECT 1 FROM data_migrations WHERE name = ?", (_EDGAR_DE_RATIO_MIGRATION,)
            ).fetchone()
            if done is not None:
                return
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            claimed = conn.execute(
                "INSERT OR IGNORE INTO data_migrations (name, applied_at) VALUES (?, ?)",
                (_EDGAR_DE_RATIO_MIGRATION, self._now_utc_iso()),
            ).rowcount
            if claimed != 1:
                conn.rollback()
                return
            rows = conn.execute(
                "SELECT symbol, as_of, debt_to_equity, raw_json FROM fundamentals_history "
                "WHERE source = 'edgar'"
            ).fetchall()
            updates = []
            for symbol, as_of, de, raw in rows:
                new_de = de / 100.0 if isinstance(de, (int, float)) else de
                new_raw = raw
                if raw:
                    try:
                        blob = json.loads(raw)
                    except (TypeError, ValueError):
                        blob = None
                    if isinstance(blob, dict):
                        v = blob.get("debt_to_equity")
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                            blob["debt_to_equity"] = v / 100.0
                            new_raw = json.dumps(blob, default=str)
                if new_de != de or new_raw != raw:
                    updates.append((new_de, new_raw, symbol, as_of))
            conn.executemany(
                "UPDATE fundamentals_history SET debt_to_equity = ?, raw_json = ? "
                "WHERE symbol = ? AND as_of = ? AND source = 'edgar'",
                updates,
            )
            conn.commit()
            logger.info(
                "HistoricalStore: data migration %s applied -- %d EDGAR "
                "fundamentals_history rows' debt_to_equity divided by 100 "
                "(x100 percent -> plain ratio).",
                _EDGAR_DE_RATIO_MIGRATION, len(updates),
            )
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            logger.warning(
                "HistoricalStore._migrate_edgar_debt_to_equity_to_ratio failed "
                "(non-fatal; retried next startup): %s", exc,
            )

    @staticmethod
    def _now_utc_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — Bars (Phase 1)
    # ─────────────────────────────────────────────────────────────────────────

    def latest_bar_date(self, symbol: str) -> Optional[pd.Timestamp]:
        """Return the most-recent stored date for *symbol*, or ``None``.

        Never raises — returns ``None`` on any DB error, so ``None`` here does
        NOT prove the symbol has no rows. Code that would write on "no rows"
        (``get_bars``'s cold start) uses ``_latest_bar_date_strict`` instead.
        """
        try:
            return self._latest_bar_date_strict(symbol)
        except Exception as exc:
            logger.debug("latest_bar_date(%s) failed: %s", symbol, exc)
            return None

    def _latest_bar_date_strict(self, symbol: str) -> Optional[pd.Timestamp]:
        """Like ``latest_bar_date`` but a DB error (or an unparseable stored
        date) RAISES instead of returning ``None``: ``None`` means only "no
        stored rows for *symbol*". A row with no close does not count (its
        session is still missing), unless the symbol has no other rows: then
        its date is returned, so history is not re-requested on every call."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT MAX(date) FROM price_bars WHERE symbol = ? AND close IS NOT NULL",
                (symbol.upper(),),
            ).fetchone()
            if not (row and row[0]):
                row = conn.execute(
                    "SELECT MAX(date) FROM price_bars WHERE symbol = ?",
                    (symbol.upper(),),
                ).fetchone()
        raw = row[0] if row else None
        return pd.Timestamp(raw) if raw else None

    def get_bars(
        self,
        symbol: str,
        lookback_days: int = 504,
        *,
        provider=None,
    ) -> pd.DataFrame:
        """Return a tz-naive OHLCV DataFrame for *symbol* with incremental top-up.

        Shape contract (identical to ``DataEngine.fetch_technical_raw()``)
        ------------------------------------------------------------------
        * Index  : tz-naive ``pd.DatetimeIndex``, sorted ascending.
        * Columns: ``["Open", "High", "Low", "Close", "Volume"]``

        Units
        -----
        *lookback_days* is a CALENDAR-day window: the result holds the stored
        bars dated on or after ``now - lookback_days`` days (504 calendar days
        ≈ 347 trading days). Providers read their own ``lookback_days`` as a
        BAR count, so the two live-fetch fallbacks below are trimmed to the
        same calendar cutoff (``_trim_to_lookback``) and every path returns
        the same window.

        Fetch logic
        -----------
        1. Read the most-recent stored date (``_latest_bar_date_strict``: a
           failed lookup raises into the DB-error fallback below, never reads
           as "no rows").
        2. If the DB is empty for this symbol, request a full
           ``settings.BARS_BACKFILL_DAYS`` backfill (that many BARS) from the
           provider.
        3. Otherwise, when an NYSE session (``holidays.NYSE``) has elapsed
           since that date, request only the delta ``(max_date, today]``.
        4. When no session has elapsed but the last stored bar was still in
           progress when it was stored (fetched on its own date before 16:30
           ET), a write-mode store requests a small refresh so the day's bar
           is not frozen at its intraday value. A readonly store serves the
           DB instead (no network call for this).
        5. Before upserting a top-up, compare its Close with the stored Close
           on the dates both cover (stored rows that were final when stored
           only). A gap above ``_ADJUSTMENT_DRIFT_TOLERANCE`` means the vendor
           re-adjusted its history (split / ex-dividend): fetch a full
           ``BARS_BACKFILL_DAYS`` backfill and replace the symbol's rows in
           one transaction, so old- and new-scale prices are never spliced.
           The first write-mode top-up of a symbol whose history has never
           been deep-checked (``price_bars_scale_check`` below
           ``_SCALE_CHECK_VERSION``) instead fetches its WHOLE stored span in
           that one call and runs the same comparison over all of it, so a
           splice stored before this check existed (deep in history, outside
           the short top-up window) is found and the symbol's rows replaced
           with the already-fetched frame. Recorded once it succeeds; a cold
           start or a successful re-backfill records it too.
        6. Otherwise upsert the new rows via ``INSERT OR REPLACE`` and return
           the trailing *lookback_days* window from the DB.

        Staleness
        ---------
        When the store has to serve rows that are behind — a completed
        session is missing and the provider failed / returned nothing / was
        unavailable / answered without a bar for that session (a lagging
        feed), or a drift re-backfill failed — the frame carries
        ``df.attrs[STALE_BARS_ATTR]`` (the ISO date of its last bar) and a
        WARNING is logged. A readonly store whose live fetch fails serves its
        stored rows under the same rule (never an empty frame while it holds
        history). A failed refresh of an in-progress bar alone is not stale.

        Substituted frames
        ------------------
        When the provider's FMP bars chain found FMP's daily frame frozen and
        served a strictly fresher yfinance frame whole instead
        (``df.attrs[SUBSTITUTED_BARS_ATTR]``, see ``data/market_data.py``), the
        store serves that one vendor's frame for the caller's whole window
        (re-requested when the store's own request was a small top-up) and
        writes NOTHING: no upsert, no drift/deep-scale-check repair, no
        scale-check record. ``_write_bars`` refuses such a frame outright.
        The stored FMP rows stay as they are until FMP serves fresh bars.

        Primary-source frames only (PR 1b)
        ----------------------------------
        A frame the chain served from a backend other than its primary
        (``attrs[BARS_PRIMARY_ATTR]`` names FMP, ``attrs["source"]`` is
        yfinance: FMP had an outage or an error) is handled exactly like a
        substituted frame: served whole, never stored. The one exception is a
        skip in ``STORABLE_PRIMARY_SKIPS`` (FMP answered a literal empty list,
        or the symbol is a latched out-of-plan value): FMP has nothing for the
        symbol, so the fallback rows are stored. A served, unstored frame (a
        substitute too) is re-served from an in-process cache for
        ``_FALLBACK_FRAME_CACHE_TTL_SECONDS`` per ``(symbol, lookback_days)``
        with no provider call. The drift check is unchanged: it compares a
        top-up with stored rows whatever their label, which is what repairs
        rows a fallback stored before this rule existed.

        Partial last bar
        ----------------
        A DB-served frame whose last bar was stored mid-session (before that
        day's final cutoff) and is now past the cutoff with no successful
        refresh (the provider failed, or a readonly store never refreshes)
        carries ``df.attrs[PARTIAL_BAR_ATTR]`` (the ISO date of that bar) and
        a WARNING is logged. The price is real but not final. This is
        disclosure only: it is NOT stale (no session is missing) and never
        blocks a cycle. Not set intraday on the bar's own date, after a
        successful post-cutoff refresh, or on a readonly live-fetch frame. A
        frame can carry both markers.

        Fallback hierarchy
        ------------------
        * DB error: log WARNING, fall back to a direct provider fetch
          (trimmed to the same calendar window, never persisted). This
          includes a failed latest-stored-date lookup, so a transient DB
          error never runs a cold-start backfill (or records the scale check)
          over a symbol's existing history.
        * Total failure (DB error + provider error): return empty DataFrame
          (CONSTRAINT #4 — no fabricated rows).
        """
        symbol = symbol.upper()
        _provider = self._resolve_provider(provider)

        try:
            return self._get_bars_db_path(symbol, lookback_days, _provider)
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_bars(%s) DB path failed (%s); falling back to live.",
                symbol, exc,
            )
            return _trim_to_lookback(
                self._live_fetch(symbol, _bar_count_for_calendar_window(lookback_days), _provider),
                lookback_days,
            )

    def read_stored_bars(self, symbol: str, lookback_days: int = 3650) -> pd.DataFrame:
        """The STORED ``price_bars`` rows for *symbol* within the trailing
        *lookback_days* calendar days, and nothing else: no top-up, no
        provider, no network call, no write -- unlike :meth:`get_bars`.

        For offline readers that must not reach a vendor (e.g.
        ``scripts/score_pending_forecasts.py`` scoring forecasts of symbols
        that have left the universe from the bars already stored). Same
        shape as :meth:`get_bars`. Empty frame when the symbol has no rows
        or on any DB error (CONSTRAINT #4/#6: never fabricated, never
        raises).
        """
        try:
            return self._read_from_db(str(symbol).upper(), int(lookback_days))
        except Exception as exc:  # noqa: BLE001 - dead-letter: an empty frame, never a crash
            logger.warning("HistoricalStore.read_stored_bars(%s) failed: %s", symbol, exc)
            return pd.DataFrame(columns=_DF_COLUMNS)

    def get_bars_bulk(
        self,
        symbols: List[str],
        lookback_days: int = 504,
        *,
        provider=None,
        sink=None,
    ) -> Dict[str, pd.DataFrame]:
        """Fetch price bars for multiple symbols concurrently via bounded
        worker threads (network/DB I/O bound, same
        ``settings.DATA_FETCH_MAX_CONCURRENCY`` pattern already used by
        ``data_engine.py``'s per-ticker loops).

        One symbol's failure never drops any other symbol's result (CLAUDE.md's
        per-ticker try/except convention) -- returns whatever subset
        succeeded, logging (not raising) on each individual failure.

        ``sink`` (optional ``data.partial_results.PartialResults``) gets each
        non-empty frame as soon as its symbol finishes (``mark_no_data`` for a
        symbol that finished empty or failed), so a caller whose deadline
        expires mid-batch can keep the symbols that completed. Once the
        caller closes the sink no new symbol is started.
        """
        symbols = [s.upper() for s in symbols if isinstance(s, str) and s]
        results: Dict[str, pd.DataFrame] = {}
        if not symbols:
            return results

        def _fetch_one(sym: str) -> Tuple[str, Optional[pd.DataFrame]]:
            # The caller closed the sink: it gave up on this batch (timeout),
            # so don't start another fetch whose result nobody reads.
            if sink is not None and sink.closed:
                return sym, None
            try:
                df = self.get_bars(sym, lookback_days, provider=provider)
                if sink is not None:
                    if df is not None and not df.empty:
                        sink.put(sym, df)
                    else:
                        sink.mark_no_data(sym)
                return sym, df
            except Exception as exc:  # noqa: BLE001 - per-ticker isolation, never abort the batch
                logger.error(f"get_bars_bulk: failed to fetch {sym}: {exc}")
                if sink is not None:
                    sink.mark_no_data(sym)
                return sym, None

        from settings import settings as _s  # avoid circular import

        workers = max(1, min(len(symbols), int(getattr(_s, "DATA_FETCH_MAX_CONCURRENCY", 8))))
        if workers == 1 or len(symbols) <= 1:
            pairs = [_fetch_one(sym) for sym in symbols]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                pairs = list(pool.map(_fetch_one, symbols))
        return {sym: df for sym, df in pairs if df is not None}

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — Account snapshots (Phase 2)
    # ─────────────────────────────────────────────────────────────────────────

    def save_account_snapshot(self, snapshot: "AccountSnapshot") -> int:
        """Persist *snapshot* and its positions in a single transaction.

        Returns the new ``snapshot_id`` on success, or ``-1`` on any error
        (never raises — CONSTRAINT #6).  The transaction is rolled back on
        any failure so a partial write never corrupts state.
        """
        try:
            self._check_mock_connection()
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    
                    cursor = conn.execute(
                        """
                        INSERT INTO account_snapshots
                            (fetched_at, buying_power, total_equity, total_dividends, source)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            snapshot.fetched_at.isoformat(),
                            snapshot.buying_power,
                            snapshot.total_equity,
                            snapshot.total_dividends,
                            "robinhood",
                        ),
                    )
                    snapshot_id: int = cursor.lastrowid  # type: ignore[assignment]

                    position_rows = [
                        (
                            snapshot_id,
                            sym,
                            pos.quantity,
                            pos.average_cost,
                            pos.current_price,
                            pos.market_value,
                            pos.unrealized_pl,
                            pos.dividends_received,
                            pos.name,
                        )
                        for sym, pos in snapshot.positions.items()
                    ]
                    conn.executemany(
                        """
                        INSERT INTO account_positions
                            (snapshot_id, symbol, qty, avg_cost, current_price,
                             market_value, unrealized_pl, dividends_received, name)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        position_rows,
                    )
            logger.info(
                "HistoricalStore: saved account snapshot %d (%d positions).",
                snapshot_id, len(position_rows),
            )
            return snapshot_id

        except Exception as exc:
            logger.warning("HistoricalStore.save_account_snapshot failed: %s", exc)
            return -1

    def _sqlite_file_missing(self) -> bool:
        """True when this store's SQLite file does not exist (a bare path or a
        ``sqlite:///`` URL); False for any other backend or an in-memory DB."""
        path = self._db_path
        if path.startswith("sqlite:///"):
            path = path[len("sqlite:///"):]
        elif "://" in path:
            return False
        if not path or path == ":memory:":
            return False
        return not os.path.exists(path)

    def latest_account_snapshot(
        self, *, raise_on_error: bool = False
    ) -> Optional["AccountSnapshot"]:
        """Return the most-recently stored ``AccountSnapshot``, or ``None``.

        Reconstructs a fully-typed ``AccountSnapshot`` (including the positions
        dict) from the DB.  Returns ``None`` on an empty DB (no row, or no
        ``account_snapshots`` table yet — nothing was ever stored).

        Any other error is logged and returns ``None`` by default, which
        callers that only need *a* snapshot rely on. ``raise_on_error=True``
        re-raises it instead, for callers that must tell "nothing stored" from
        "could not read" (``fetch_account_snapshot``'s cold-state check behind
        ``GET /data/account``'s 404 vs 503, and ``pilots/var_es.py``).
        """
        try:
            with self._lock:
                conn = self._get_conn()
                snap_row = conn.execute(
                    """
                    SELECT snapshot_id, fetched_at, buying_power, total_equity, total_dividends
                    FROM account_snapshots
                    ORDER BY fetched_at DESC
                    LIMIT 1
                    """
                ).fetchone()
                if snap_row is None:
                    return None

                snapshot_id, fetched_at_str, buying_power, total_equity, total_dividends = snap_row

                pos_rows = conn.execute(
                    """
                    SELECT symbol, qty, avg_cost, current_price,
                           market_value, unrealized_pl, dividends_received, name
                    FROM account_positions
                    WHERE snapshot_id = ?
                    """,
                    (snapshot_id,),
                ).fetchall()

            # Reconstruct dataclasses — lazy import avoids circular dependency.
            from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition

            positions: Dict[str, "PortfolioPosition"] = {}
            for row in pos_rows:
                sym, qty, avg_cost, current_price, market_value, unrealized_pl, divs, name = row
                if qty is None:
                    # Same rule as the live fetch: a holding with no share
                    # count stays in the dict as 0 shares ("not held"), so the
                    # symbol stays tracked (data/portfolio_sync.py keys off
                    # these keys); logged so it isn't silent.
                    logger.warning(
                        "HistoricalStore: stored position %s has NULL qty; "
                        "read as 0 shares (not held).", sym,
                    )
                    qty = 0.0
                # NULL avg_cost stays None (unknown), never a fabricated 0.0
                # "$0.00 avg cost" (CONSTRAINT #4); no basis -> no P&L below.
                cost_basis = qty * avg_cost if avg_cost is not None else None
                # CONSTRAINT #4: an unpriced position stays unpriced. NULL
                # (and a legacy 0.0 price written before the fix, which was
                # always the `price or 0.0` stand-in) -> all four value
                # fields None, never 0.0 / a -100 % P&L. No real cost basis
                # -> no P&L either.
                if current_price is None or current_price <= 0:
                    current_price = market_value = unrealized_pl = None
                if unrealized_pl is None or not cost_basis or cost_basis <= 0:
                    unrealized_pl = None
                    unrealized_pl_pct = None
                else:
                    unrealized_pl_pct = (unrealized_pl / cost_basis) * 100.0
                positions[sym] = PortfolioPosition(
                    symbol=sym,
                    quantity=qty,
                    average_cost=avg_cost,
                    current_price=current_price,
                    market_value=market_value,
                    unrealized_pl=unrealized_pl,
                    unrealized_pl_pct=unrealized_pl_pct,
                    dividends_received=divs,
                    name=name or sym,
                )

            fetched_at = datetime.fromisoformat(fetched_at_str)
            # NULL columns stay None (unknown), never `or 0.0`: a missing
            # equity is not a $0 equity (CONSTRAINT #4). A stored real 0.0 is
            # returned as 0.0.
            return AccountSnapshot(
                positions=positions,
                buying_power=buying_power,
                total_equity=total_equity,
                total_dividends=total_dividends,
                fetched_at=fetched_at,
            )

        except Exception as exc:
            if "no such table" in str(exc).lower():
                # Schema never created: a cold store, not a read failure.
                return None
            if self._readonly and self._sqlite_file_missing():
                # A read-only open of a DB file that does not exist yet:
                # nothing was ever stored. (The same sqlite error for a file
                # that DOES exist — permissions, a bad path — stays an error.)
                return None
            logger.warning("HistoricalStore.latest_account_snapshot failed: %s", exc)
            if raise_on_error:
                raise
            return None

    def account_snapshot_history(
        self, since: Optional[datetime] = None
    ) -> pd.DataFrame:
        """Return a DataFrame of account-level metrics across all stored snapshots.

        Columns: ``fetched_at``, ``buying_power``, ``total_equity``,
        ``total_dividends``, ordered ascending by ``fetched_at``.

        Returns an empty DataFrame on error (never raises — CONSTRAINT #6).
        Useful for equity-curve panels (out of scope for Phase 2; unlocked here).
        """
        try:
            since_str = since.isoformat() if since is not None else None
            with self._lock:
                conn = self._get_conn()
                if since_str is not None:
                    rows = conn.execute(
                        """
                        SELECT fetched_at, buying_power, total_equity, total_dividends
                        FROM account_snapshots
                        WHERE fetched_at >= ?
                        ORDER BY fetched_at ASC
                        """,
                        (since_str,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT fetched_at, buying_power, total_equity, total_dividends
                        FROM account_snapshots
                        ORDER BY fetched_at ASC
                        """
                    ).fetchall()

            if not rows:
                return _EMPTY_HISTORY_DF.copy()

            return pd.DataFrame(
                rows,
                columns=["fetched_at", "buying_power", "total_equity", "total_dividends"],
            )

        except Exception as exc:
            logger.warning("HistoricalStore.account_snapshot_history failed: %s", exc)
            return _EMPTY_HISTORY_DF.copy()

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — Fundamentals (Phase 3)
    # ─────────────────────────────────────────────────────────────────────────

    def get_fundamentals(
        self,
        symbol: str,
        max_age_days: int = 1,
        *,
        provider=None,
    ) -> Dict[str, float]:
        """Return a typed fundamentals dict for *symbol*, refreshing when stale.

        Cache policy
        ------------
        1. Read the newest ``fundamentals_history`` row for *symbol*.
        2. If the row's ``as_of`` date is within *max_age_days* of today → return
           the eight typed columns as a ``{column_name: float}`` dict.  Missing DB
           fields are ``NaN``, NEVER ``0.0`` (CONSTRAINT #4).
        3. Otherwise resolve the provider (injectable for tests; defaults to
           ``data.market_data.get_provider()``) and call
           ``provider.get_fundamentals(symbol)``.  Map yfinance-style keys to the
           typed columns, INSERT OR REPLACE, and return the typed dict.
        4. Total failure (DB error + provider error) → ``{}`` (CONSTRAINT #6).

        Parameters
        ----------
        symbol:
            Ticker (case-insensitive).
        max_age_days:
            Rows older than this many days trigger a live refetch.  Default 1.
        provider:
            Injectable market-data provider.  ``None`` uses the module singleton.

        Returns
        -------
        Dict[str, float]
            Keys: pe_ratio, pb_ratio, roe, dividend_yield, market_cap, eps,
            operating_margin, debt_to_equity.  Values are ``float`` or ``NaN``.
            Returns ``{}`` on total failure.
        """
        symbol = symbol.upper()
        from settings import settings as _s  # avoid circular import

        # ── Step 1: try DB cache ─────────────────────────────────────────────
        try:
            cached = self._read_fundamentals_row(symbol)
            if cached is not None:
                as_of_str, typed_dict, _raw = cached
                as_of = datetime.strptime(as_of_str, "%Y-%m-%d").date()
                today_date = datetime.now(timezone.utc).date()
                age_days = (today_date - as_of).days
                if age_days < max_age_days:
                    logger.debug(
                        "HistoricalStore.get_fundamentals(%s): cache hit (age %d d).",
                        symbol, age_days,
                    )
                    return typed_dict
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals(%s): DB read failed: %s; "
                "falling through to live fetch.", symbol, exc,
            )

        # ── Step 2: live fetch ───────────────────────────────────────────────
        _provider = self._resolve_provider(provider)
        if _provider is None:
            logger.warning(
                "HistoricalStore.get_fundamentals(%s): no provider; returning {}.",
                symbol,
            )
            return {}

        try:
            raw: Dict[str, Any] = _provider.get_fundamentals(symbol) or {}
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals(%s): provider fetch failed: %s; "
                "returning {}.", symbol, exc,
            )
            return {}

        typed = _raw_to_typed_fundamentals(raw)

        # ── Step 3: upsert into DB ───────────────────────────────────────────
        # Never cache a totally empty provider response as if it were fresh
        # data — an empty ``raw`` dict means the provider returned nothing
        # (a common yfinance/Yahoo failure mode), and upserting it anyway
        # would make the next call within `max_age_days` read back a
        # "fresh" all-NaN row instead of retrying the live fetch, silently
        # suppressing recovery until the TTL expires (cache poisoning).
        # A non-empty `raw` with some missing fields is legitimate partial
        # data and is still cached as-is.
        if _fundamentals_payload_is_empty(raw):
            logger.warning(
                "HistoricalStore.get_fundamentals(%s): provider returned an "
                "empty response (or one whose numeric fields are all NaN); skipping "
                "DB upsert so the next call retries instead of reading back a "
                "stale all-NaN cache hit.", symbol,
            )
            return typed

        if self._readonly:
            # A database-level read-only engine can never persist the row;
            # trying only logged a "readonly database" WARNING per call.
            logger.debug(
                "HistoricalStore.get_fundamentals(%s): read-only store; not "
                "caching the live fetch.", symbol,
            )
            return typed

        try:
            # ``raw`` is passed so a per-symbol ``_source`` key (embedded by a
            # fallback-capable provider) wins over the provider object's own
            # chain-level label. Absent the key this is unchanged behavior.
            self._upsert_fundamentals(
                symbol, typed, raw, source=_source_name(_provider, raw)
            )
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals(%s): DB write failed: %s "
                "(result still returned to caller).", symbol, exc,
            )

        return typed

    def get_fundamentals_raw(
        self,
        symbol: str,
        max_age_days: int = 1,
        *,
        provider=None,
    ) -> Dict[str, Any]:
        """Return the FULL raw fundamentals dict for *symbol*, refreshing when stale.

        Unlike ``get_fundamentals()`` (which returns only the eight typed
        columns), this returns the ORIGINAL raw provider dict — full shape,
        suitable for ``FundamentalDataDTO.from_raw_dict()``, which reads many
        more fields (``sector``, ``company_name``, ``book_value``,
        ``payout_ratio``, ``dividend_growth_rate``, ``current_ratio``, etc.)
        than the eight typed columns carry.

        Cache policy
        ------------
        1. Read the newest ``fundamentals_history`` row for *symbol* via the
           SAME ``_read_fundamentals_row()`` helper ``get_fundamentals()``
           uses (it already reads ``raw_json`` internally, just doesn't
           expose it).
        2. If the row's ``as_of`` date is within *max_age_days* of today,
           parse ``raw_json`` and return it directly — **no provider call**.
           A missing/unparsable/non-dict ``raw_json`` on an otherwise-fresh
           row falls through to a live fetch (never fabricated — CONSTRAINT #4).
        3. Otherwise resolve the provider (injectable for tests; defaults to
           ``data.market_data.get_provider()``) and call
           ``provider.get_fundamentals(symbol)``.  Persist via the SAME
           ``_upsert_fundamentals()`` write path ``get_fundamentals()`` uses
           — so the typed columns AND raw_json stay consistent between the
           two methods — and return the fresh raw dict verbatim.
        4. Total failure (DB error + provider error) → ``{}`` (CONSTRAINT #6).

        Parameters
        ----------
        symbol:
            Ticker (case-insensitive).
        max_age_days:
            Rows older than this many days trigger a live refetch.  Default 1.
        provider:
            Injectable market-data provider.  ``None`` uses the module singleton.

        Returns
        -------
        Dict[str, Any]
            The raw provider dict (yfinance ``.info``-shaped).  ``{}`` on
            total failure.
        """
        symbol = symbol.upper()

        # ── Step 1: try DB cache ─────────────────────────────────────────────
        try:
            cached = self._read_fundamentals_row(symbol)
            if cached is not None:
                as_of_str, _typed, raw_json_str = cached
                as_of = datetime.strptime(as_of_str, "%Y-%m-%d").date()
                today_date = datetime.now(timezone.utc).date()
                age_days = (today_date - as_of).days
                if age_days < max_age_days:
                    if raw_json_str:
                        try:
                            parsed = json.loads(raw_json_str)
                            if isinstance(parsed, dict):
                                logger.debug(
                                    "HistoricalStore.get_fundamentals_raw(%s): "
                                    "cache hit (age %d d).", symbol, age_days,
                                )
                                return parsed
                            logger.warning(
                                "HistoricalStore.get_fundamentals_raw(%s): "
                                "raw_json did not decode to a dict; falling "
                                "through to live fetch.", symbol,
                            )
                        except (TypeError, ValueError) as exc:
                            logger.warning(
                                "HistoricalStore.get_fundamentals_raw(%s): "
                                "raw_json parse failed: %s; falling through "
                                "to live fetch.", symbol, exc,
                            )
                    else:
                        logger.debug(
                            "HistoricalStore.get_fundamentals_raw(%s): fresh "
                            "row has no raw_json; falling through to live "
                            "fetch.", symbol,
                        )
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals_raw(%s): DB read failed: %s; "
                "falling through to live fetch.", symbol, exc,
            )

        # ── Step 2: live fetch ───────────────────────────────────────────────
        _provider = self._resolve_provider(provider)
        if _provider is None:
            logger.warning(
                "HistoricalStore.get_fundamentals_raw(%s): no provider; returning {}.",
                symbol,
            )
            return {}

        try:
            raw: Dict[str, Any] = _provider.get_fundamentals(symbol) or {}
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals_raw(%s): provider fetch failed: %s; "
                "returning {}.", symbol, exc,
            )
            return {}

        # ── Step 3: upsert into DB (same write path get_fundamentals() uses) ──
        # Same cache-poisoning guard as get_fundamentals(): an empty provider
        # response is "no data", not data. Upserting it wrote today's row with
        # all-NULL columns and raw_json '{}', which then shadowed the older
        # real row and was served as a fresh hit ({} here, all-NaN from
        # get_fundamentals) for max_age_days without ever retrying
        # (docs/known_issues/fundamentals_raw_empty_response_cache_poisoning_2026_11.md).
        if _fundamentals_payload_is_empty(raw):
            logger.warning(
                "HistoricalStore.get_fundamentals_raw(%s): provider returned an "
                "empty response (or one whose numeric fields are all NaN); skipping "
                "DB upsert so the next call retries instead of reading back a "
                "stale empty cache hit.", symbol,
            )
            return {}

        if self._readonly:
            # Read-only engine (API processes): the write-back could only fail
            # with "attempt to write a readonly database". Serve, don't cache.
            logger.debug(
                "HistoricalStore.get_fundamentals_raw(%s): read-only store; not "
                "caching the live fetch.", symbol,
            )
            return raw
        try:
            typed = _raw_to_typed_fundamentals(raw)
            # See get_fundamentals() above: the per-symbol ``_source`` key in
            # ``raw`` wins over the provider object's chain-level label.
            self._upsert_fundamentals(
                symbol, typed, raw, source=_source_name(_provider, raw)
            )
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_fundamentals_raw(%s): DB write failed: %s "
                "(result still returned to caller).", symbol, exc,
            )

        return raw

    def get_fundamentals_history(
        self,
        symbol: str,
        since: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """Return all stored fundamentals rows for *symbol* as a DataFrame.

        Columns: ``as_of``, ``pe_ratio``, ``pb_ratio``, ``roe``,
        ``dividend_yield``, ``market_cap``.  Ordered ascending by ``as_of``.

        Intended for point-in-time (PIT) fundamentals replay once ≥ 90 days of
        history have accumulated.  Returns an empty DataFrame on error (CONSTRAINT #6).
        """
        try:
            since_str = since.strftime("%Y-%m-%d") if since is not None else None
            with self._lock:
                conn = self._get_conn()
                if since_str is not None:
                    rows = conn.execute(
                        """
                        SELECT as_of, pe_ratio, pb_ratio, roe,
                               dividend_yield, market_cap,
                               eps, operating_margin, debt_to_equity,
                               report_date, raw_json
                        FROM fundamentals_history
                        WHERE symbol = ? AND as_of >= ?
                        ORDER BY as_of ASC
                        """,
                        (symbol.upper(), since_str),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT as_of, pe_ratio, pb_ratio, roe,
                               dividend_yield, market_cap,
                               eps, operating_margin, debt_to_equity,
                               report_date, raw_json
                        FROM fundamentals_history
                        WHERE symbol = ?
                        ORDER BY as_of ASC
                        """,
                        (symbol.upper(),),
                    ).fetchall()

            if not rows:
                return pd.DataFrame(
                    columns=[
                        "as_of", "pe_ratio", "pb_ratio", "roe", "dividend_yield", "market_cap",
                        "eps", "operating_margin", "debt_to_equity", "report_date", "raw_json"
                    ]
                )

            return pd.DataFrame(
                rows,
                columns=[
                    "as_of", "pe_ratio", "pb_ratio", "roe", "dividend_yield", "market_cap",
                    "eps", "operating_margin", "debt_to_equity", "report_date", "raw_json"
                ],
            )

        except Exception as exc:
            logger.warning("HistoricalStore.get_fundamentals_history failed: %s", exc)
            return pd.DataFrame(
                columns=[
                    "as_of", "pe_ratio", "pb_ratio", "roe", "dividend_yield", "market_cap",
                    "eps", "operating_margin", "debt_to_equity", "report_date", "raw_json"
                ]
            )

    # Point-in-time eligibility shared by every *_asof fundamentals read: the
    # row's report (filing) date AND the date it was written must both be on
    # or before the decision date. ``as_of`` is the write date: a daily
    # snapshot fetched today can carry an older quarter-end ``report_date``
    # but today's price-based ratios, so report_date alone would let it leak
    # into an earlier decision (docs/known_issues/pit_fundamentals_write_date_guard_2026_11.md).
    # EDGAR backfill rows set as_of = report_date, so they are unaffected.
    _PIT_FUNDAMENTALS_WHERE = (
        "symbol = ? AND report_date IS NOT NULL AND report_date <= ? "
        "AND substr(as_of, 1, 10) <= ?"
    )
    _PIT_FUNDAMENTALS_ORDER = "ORDER BY report_date DESC, as_of DESC"
    _PIT_FUNDAMENTALS_COLS = (
        "pe_ratio, pb_ratio, roe, market_cap, eps, operating_margin, raw_json"
    )

    @staticmethod
    def _pit_row_with_gross_margin(row: tuple) -> tuple:
        """Swap the trailing ``raw_json`` of a ``_PIT_FUNDAMENTALS_COLS`` row
        for its ``grossMargins`` value (no typed column holds it). ``None``
        when the payload is absent, unreadable or has no such key."""
        try:
            gross = json.loads(row[-1]).get("grossMargins")
        except (TypeError, ValueError, AttributeError):
            gross = None
        return (*row[:-1], gross)

    @staticmethod
    def _pit_fundamentals_from_row(row: Optional[tuple]) -> Dict[str, float]:
        """The 9-key dict ``get_fundamentals_asof`` returns, from one
        ``_pit_row_with_gross_margin`` row (all NaN for ``None``)."""
        nan = float('nan')
        out = {
            "book_to_market": nan,
            "earnings_yield": nan,
            "quality_factor_score": nan,
            "log_market_cap": nan,
            "pe_ratio": nan,
            "pb_ratio": nan,
            "roe": nan,
            "market_cap": nan,
            "eps": nan
        }
        if not row:
            return out
        pe, pb, roe_val, mcap, eps_val, op_margin, gross_margin = row

        if pe is not None:
            out["pe_ratio"] = float(pe)
            if pe > 0:
                out["earnings_yield"] = 1.0 / float(pe)

        if pb is not None:
            out["pb_ratio"] = float(pb)
            if pb > 0:
                out["book_to_market"] = 1.0 / float(pb)

        if mcap is not None:
            out["market_cap"] = float(mcap)
            if mcap > 0:
                out["log_market_cap"] = math.log(float(mcap))

        if eps_val is not None:
            out["eps"] = float(eps_val)

        if roe_val is not None:
            out["roe"] = float(roe_val)

        # Same definition as live scoring (processing_engine): mean of the
        # available profitability measures, all fractions; no debt fallback.
        out["quality_factor_score"] = mean_of_available(roe_val, op_margin, gross_margin)
        return out

    def get_fundamentals_asof(self, symbol: str, as_of_date: datetime) -> Dict[str, float]:
        """Return the latest fundamentals_history row known on ``as_of_date``:
        ``report_date <= as_of_date`` and written (``as_of``) on or before it.

        Returns exact 9 keys: book_to_market, earnings_yield, quality_factor_score,
        log_market_cap, pe_ratio, pb_ratio, roe, market_cap, eps.
        If no such row exists, returns all NaNs.
        """
        as_of_str = as_of_date.strftime("%Y-%m-%d")
        row = None
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    f"""
                    SELECT {self._PIT_FUNDAMENTALS_COLS}
                    FROM fundamentals_history
                    WHERE {self._PIT_FUNDAMENTALS_WHERE}
                    {self._PIT_FUNDAMENTALS_ORDER}
                    LIMIT 1
                    """,  # nosec B608 - class constants, no user input
                    (symbol.upper(), as_of_str, as_of_str)
                ).fetchone()
        except Exception as exc:
            logger.warning("HistoricalStore.get_fundamentals_asof failed: %s", exc)
            row = None

        if row:
            row = self._pit_row_with_gross_margin(row)
        return self._pit_fundamentals_from_row(row)

    def get_fundamentals_pit_rows(self, symbol: str) -> List[tuple]:
        """Every PIT-eligible fundamentals row for *symbol* in one read, for a
        caller that needs ``get_fundamentals_asof`` at many dates (the ML
        training panel). Each item is ``(report_date, as_of_day, row)`` where
        ``row`` feeds :meth:`_pit_fundamentals_from_row`; sorted ascending by
        ``(report_date, as_of)``. ``[]`` on any failure (CONSTRAINT #6)."""
        try:
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    f"""
                    SELECT report_date, substr(as_of, 1, 10), {self._PIT_FUNDAMENTALS_COLS}
                    FROM fundamentals_history
                    WHERE symbol = ? AND report_date IS NOT NULL
                    ORDER BY report_date ASC, as_of ASC
                    """,  # nosec B608 - class constants, no user input
                    (symbol.upper(),),
                ).fetchall()
            return [
                (str(r[0]), str(r[1]), self._pit_row_with_gross_margin(tuple(r[2:])))
                for r in rows
            ]
        except Exception as exc:
            logger.warning("HistoricalStore.get_fundamentals_pit_rows failed: %s", exc)
            return []

    def get_fundamentals_raw_json_asof(self, symbol: str, as_of_date: datetime) -> Optional[str]:
        """Return the most recent ``fundamentals_history.raw_json`` whose
        ``report_date <= as_of_date`` -- the same point-in-time convention as
        ``get_fundamentals_asof`` (``report_date``, the causal filing date,
        not ``as_of``, the cache-write timestamp) -- for a caller that needs
        the raw JSON blob (e.g. ``sector_selection_engine``'s
        ``longBusinessSummary`` lookup via
        ``data.sector_embeddings.resolve_target_description``) rather than
        the 9 typed numeric fields ``get_fundamentals_asof`` returns.

        Returns ``None`` when no row is stored with ``report_date <=
        as_of_date`` -- e.g. every stored row predates PIT tracking
        (``report_date IS NULL``, excluded rather than trusted) or the
        symbol has no fundamentals history at all -- NEVER the most recent
        row regardless of date, which would leak future information into a
        backtest/replay caller (no-lookahead-bias guarantee, secondary
        audit 2026-08-24 -- see
        docs/known_issues/sector_selection_similarity_lookahead.md).
        """
        as_of_str = as_of_date.strftime("%Y-%m-%d")
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    f"""
                    SELECT raw_json
                    FROM fundamentals_history
                    WHERE {self._PIT_FUNDAMENTALS_WHERE}
                    {self._PIT_FUNDAMENTALS_ORDER}
                    LIMIT 1
                    """,  # nosec B608 - class constants, no user input
                    (symbol.upper(), as_of_str, as_of_str),
                ).fetchone()
                return row[0] if row and row[0] else None
        except Exception as exc:
            logger.warning("HistoricalStore.get_fundamentals_raw_json_asof failed: %s", exc)
            return None

    def upsert_fundamentals_pit(
        self,
        symbol: str,
        typed: Dict[str, float],
        raw: Dict[str, Any],
        *,
        report_date: str,
        source: str,
    ) -> None:
        """INSERT OR REPLACE one fundamentals row deduped on report_date.
        
        This overrides as_of to be equal to report_date, ensuring historical idempotence.
        """
        now_ts = self._now_utc_iso()
        raw_json_str = json.dumps(raw, default=str)

        def _db_val(v: float):
            if isinstance(v, float) and math.isnan(v):
                return None
            return v

        from db_config import session_scope, get_dbapi_connection
        try:
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO fundamentals_history
                            (symbol, as_of, pe_ratio, pb_ratio, roe, dividend_yield,
                             market_cap, eps, operating_margin, debt_to_equity,
                             raw_json, report_date, source, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            symbol.upper(),
                            report_date,  # as_of = report_date
                            _db_val(typed.get("pe_ratio", float("nan"))),
                            _db_val(typed.get("pb_ratio", float("nan"))),
                            _db_val(typed.get("roe", float("nan"))),
                            _db_val(typed.get("dividend_yield", float("nan"))),
                            _db_val(typed.get("market_cap", float("nan"))),
                            _db_val(typed.get("eps", float("nan"))),
                            _db_val(typed.get("operating_margin", float("nan"))),
                            _db_val(typed.get("debt_to_equity", float("nan"))),
                            raw_json_str,
                            report_date,
                            source,
                            now_ts,
                        )
                    )
        except Exception as exc:
            logger.warning(
                "HistoricalStore.upsert_fundamentals_pit(%s) failed: %s", symbol, exc,
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — Macro history (Phase 3)
    # ─────────────────────────────────────────────────────────────────────────

    def get_macro(
        self,
        series_id: str,
        *,
        lookback_days: Optional[int] = None,
        data_engine=None,
    ) -> pd.Series:
        """Return a tz-naive date-indexed Series for *series_id* from ``macro_history``.

        Top-up logic
        ------------
        1. Read all rows for *series_id* from ``macro_history``.
        2. If the most-recent row's ``fetched_at`` is less than
           ``settings.MACRO_REFRESH_HOURS`` old, return the cached series.
        3. Otherwise call ``data_engine.fetch_macro_history()`` (every FRED series
           — VIXCLS, T10Y2Y, etc.) and upsert every series via INSERT OR REPLACE,
           then return the union for *series_id*. Once the table holds every
           series the call is INCREMENTAL (``observation_start`` = the stalest live
           series' newest real date minus ``_MACRO_REVISION_OVERLAP_DAYS``): the
           overlap's revised values replace the stored ones and nothing between
           the stored tail and today is skipped. A full-history pull happens when
           a required series has no rows, or the oldest row is more than
           ``_MACRO_FULL_REFRESH_DAYS`` days past its fetch.
        4. If *lookback_days* is provided, slice the tail.
        5. Total failure → empty ``pd.Series`` (CONSTRAINT #6).

        Parameters
        ----------
        series_id:
            FRED series identifier (``'VIXCLS'``, ``'T10Y2Y'``, etc.).
        lookback_days:
            If provided, returns only the last *lookback_days* rows by date.
        data_engine:
            Injectable ``DataEngine`` instance.  ``None`` constructs a real one
            (requires FRED_API_KEY to be set in the environment).

        Returns
        -------
        pd.Series
            tz-naive DatetimeIndex, values are floats. Dates with no real
            FRED observation are OMITTED entirely (not included as NaN) —
            see ``_read_macro_series``'s docstring for why this matters to
            ``merge_asof``/rolling-window consumers. Empty Series on total
            failure.
        """
        from settings import settings as _s  # avoid circular import

        # ── Step 1: read cached series ───────────────────────────────────────
        try:
            cached_df = self._read_macro_series(series_id)
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_macro(%s): DB read failed: %s; "
                "falling through to live fetch.", series_id, exc,
            )
            cached_df = pd.DataFrame()

        # ── Step 2: decide whether top-up is needed ──────────────────────────
        needs_topup = True
        if not cached_df.empty:
            try:
                latest_fetched_at_str = self._latest_macro_fetched_at(series_id)
                if latest_fetched_at_str:
                    latest_fetched_at = datetime.fromisoformat(latest_fetched_at_str)
                    if latest_fetched_at.tzinfo is None:
                        latest_fetched_at = latest_fetched_at.replace(tzinfo=timezone.utc)
                    age_hours = (
                        datetime.now(timezone.utc) - latest_fetched_at
                    ).total_seconds() / 3600.0
                    if age_hours < _s.MACRO_REFRESH_HOURS:
                        needs_topup = False
                        logger.debug(
                            "HistoricalStore.get_macro(%s): cache fresh (age %.1fh < %dh).",
                            series_id, age_hours, _s.MACRO_REFRESH_HOURS,
                        )
                        # A fresh fetch can still have stored the newest date
                        # as NULL because FRED had not posted it yet; retry
                        # that hourly instead of waiting out the whole window.
                        if age_hours >= _MACRO_PENDING_RETRY_HOURS:
                            pending_date = self._macro_pending_observation_date(series_id)
                            if pending_date is not None:
                                needs_topup = True
                                logger.info(
                                    "HistoricalStore.get_macro(%s): newest row %s has no "
                                    "value yet (FRED publishes it late); retrying the "
                                    "top-up (last fetch %.1fh ago).",
                                    series_id, pending_date, age_hours,
                                )
            except Exception as exc:
                logger.debug(
                    "HistoricalStore.get_macro(%s): freshness check failed: %s; "
                    "will top-up.", series_id, exc,
                )

        # ── Step 3: top-up via DataEngine if stale ───────────────────────────
        # A read-only store (API processes) can never persist a top-up, and the
        # re-read below would return the same cache, so a fetch here is pure
        # waste: every configured FRED series, full history, per request -- and
        # on EVERY request for a series with no rows (any unknown ?series=).
        # Same guard as get_bars()/get_fundamentals(); the daemon's write-mode
        # store keeps macro_history fresh
        # (docs/known_issues/get_macro_readonly_futile_fred_refetch_2026_11.md).
        if needs_topup and self._readonly:
            logger.debug(
                "HistoricalStore.get_macro(%s): read-only store; serving the cache "
                "without a FRED top-up.", series_id,
            )
            needs_topup = False
        # A series with no rows always "needs" a top-up, so without a memory a
        # write-mode store re-ran fetch_macro_history() (every FRED series) on
        # every call for an id FRED never returns. Skip it while a previous
        # top-up that left this id empty is younger than MACRO_REFRESH_HOURS.
        # Only consulted when the cache is empty: series with rows keep the
        # normal fetched_at staleness rule above.
        if needs_topup and cached_df.empty:
            with self._macro_empty_lock:
                last_empty = self._macro_empty_topup_at.get(series_id)
            if last_empty is not None:
                age_hours = (_monotonic_now() - last_empty) / 3600.0
                if 0.0 <= age_hours < _s.MACRO_REFRESH_HOURS:
                    logger.debug(
                        "HistoricalStore.get_macro(%s): no rows, and a top-up "
                        "%.1fh ago returned none; not refetching FRED until "
                        "%dh have passed.", series_id, age_hours, _s.MACRO_REFRESH_HOURS,
                    )
                    needs_topup = False
        topup_attempted = False
        if needs_topup:
            try:
                _de = self._resolve_data_engine(data_engine)
                topup_attempted = _de is not None
                if _de is not None:
                    macro_df = self._fetch_macro_frame(_de, self._macro_incremental_start())
                    if macro_df is not None and not macro_df.empty:
                        self._upsert_macro(macro_df, source="fred")
                        # Re-read after upsert
                        try:
                            cached_df = self._read_macro_series(series_id)
                        except Exception:
                            pass
                        logger.info(
                            "HistoricalStore.get_macro(%s): topped up %d rows from FRED.",
                            series_id, len(macro_df),
                        )
                    else:
                        logger.warning(
                            "HistoricalStore.get_macro(%s): fetch_macro_history() returned "
                            "empty; proceeding with cached data.", series_id,
                        )
            except Exception as exc:
                logger.warning(
                    "HistoricalStore.get_macro(%s): top-up failed: %s; "
                    "returning cached data.", series_id, exc,
                )
        if topup_attempted:
            with self._macro_empty_lock:
                if cached_df.empty:
                    self._macro_empty_topup_at[series_id] = _monotonic_now()
                else:
                    self._macro_empty_topup_at.pop(series_id, None)

        if cached_df.empty:
            return pd.Series(dtype=float, name=series_id)

        series = cached_df["value"].copy()
        series.index = pd.DatetimeIndex(cached_df["date"])
        series.index = series.index.tz_localize(None)
        series.name = series_id
        series = series.sort_index()

        if lookback_days is not None and lookback_days > 0:
            cutoff = pd.Timestamp.now(tz=None) - pd.Timedelta(days=lookback_days)
            series = series[series.index >= cutoff]

        return series

    # ─────────────────────────────────────────────────────────────────────────
    # Private implementation helpers — fundamentals (Phase 3)
    # ─────────────────────────────────────────────────────────────────────────

    def _read_fundamentals_row(self, symbol: str):
        """Return ``(as_of_str, typed_dict, raw_json_str)`` or ``None``.

        Note: ``report_date`` (the genuine announcement/quarter-end date used
        by ``validation/pit_fundamentals.py``) is stored in its own column
        but intentionally NOT returned in this 3-tuple to keep the existing
        call-site contract unchanged (``get_fundamentals()`` only ever
        consumed ``typed_dict`` + ``raw_json_str``). Use
        ``_read_fundamentals_row_with_report_date`` when the report date is
        needed directly instead of re-parsing ``raw_json``.
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                """
                SELECT as_of, pe_ratio, pb_ratio, roe, dividend_yield,
                       market_cap, eps, operating_margin, debt_to_equity,
                       raw_json
                FROM fundamentals_history
                WHERE symbol = ?
                ORDER BY as_of DESC
                LIMIT 1
                """,
                (symbol,),
            ).fetchone()
        if row is None:
            return None
        as_of_str = row[0]
        typed_dict: Dict[str, float] = {
            "pe_ratio":        row[1] if row[1] is not None else float("nan"),
            "pb_ratio":        row[2] if row[2] is not None else float("nan"),
            "roe":             row[3] if row[3] is not None else float("nan"),
            "dividend_yield":  row[4] if row[4] is not None else float("nan"),
            "market_cap":      row[5] if row[5] is not None else float("nan"),
            "eps":             row[6] if row[6] is not None else float("nan"),
            "operating_margin":row[7] if row[7] is not None else float("nan"),
            "debt_to_equity":  row[8] if row[8] is not None else float("nan"),
        }
        raw_json_str = row[9]
        return as_of_str, typed_dict, raw_json_str

    #: ``fundamentals_history.source`` values written by point-in-time
    #: backfills, not by a live provider fetch: their ``raw_json`` is not a
    #: provider ``info`` dict, so the last-known-good reader skips them.
    _NON_LIVE_FUNDAMENTALS_SOURCES: Tuple[str, ...] = ("edgar", "audit_injection")

    def latest_live_fundamentals_raw(
        self, symbols: List[str], *, fetched_since_utc: datetime,
    ) -> Dict[str, Tuple[Dict[str, Any], str, str]]:
        """``{SYMBOL: (raw_dict, fetched_at_iso, source)}``: the newest
        live-fetched ``fundamentals_history`` row per symbol with
        ``fetched_at >= fetched_since_utc``. One query for the whole list.

        Read-only, no provider call. For the first-cycle last-known-good fill
        (``data/fundamentals_fallback.py``), which applies its own age rule.
        Rows from point-in-time backfills (``_NON_LIVE_FUNDAMENTALS_SOURCES``)
        and rows whose ``raw_json`` is missing, unparsable or not a non-empty
        dict are skipped (never fabricated). Any failure -> ``{}`` (never
        raises).
        """
        syms = sorted({str(s).upper() for s in symbols if s})
        if not syms:
            return {}
        try:
            since = fetched_since_utc
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            since_iso = since.astimezone(timezone.utc).isoformat()
            sym_marks = ",".join("?" for _ in syms)
            src_marks = ",".join("?" for _ in self._NON_LIVE_FUNDAMENTALS_SOURCES)
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    f"""
                    SELECT symbol, fetched_at, raw_json, source
                    FROM fundamentals_history
                    WHERE symbol IN ({sym_marks})
                      AND source NOT IN ({src_marks})
                      AND fetched_at >= ?
                    ORDER BY symbol, fetched_at DESC
                    """,  # nosec B608 - placeholders only, no user input in the SQL text
                    (*syms, *self._NON_LIVE_FUNDAMENTALS_SOURCES, since_iso),
                ).fetchall()
        except Exception as exc:  # noqa: BLE001 - CONSTRAINT #6
            logger.warning("HistoricalStore.latest_live_fundamentals_raw failed: %s", exc)
            return {}
        out: Dict[str, Tuple[Dict[str, Any], str, str]] = {}
        for symbol, fetched_at, raw_json_str, source in rows:
            if symbol in out or not raw_json_str:
                continue
            try:
                raw = json.loads(raw_json_str)
            except (TypeError, ValueError):
                continue
            if isinstance(raw, dict) and raw:
                out[symbol] = (raw, str(fetched_at), str(source))
        return out

    def _read_fundamentals_report_date(self, symbol: str) -> Optional[str]:
        """Return the stored ``report_date`` (ISO string) for the newest row
        of *symbol*, or ``None`` if absent/unavailable. Never raises
        (CONSTRAINT #6) — used by ``validation/pit_fundamentals.py``."""
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    """
                    SELECT report_date
                    FROM fundamentals_history
                    WHERE symbol = ?
                    ORDER BY as_of DESC
                    LIMIT 1
                    """,
                    (symbol.upper(),),
                ).fetchone()
            return row[0] if row and row[0] else None
        except Exception as exc:
            logger.debug(
                "_read_fundamentals_report_date(%s) failed: %s", symbol, exc,
            )
            return None

    def read_fundamentals_row_as_of(
        self, symbol: str, decision_date: str
    ) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
        """``(as_of, report_date, raw_json)`` of the row that was current on
        *decision_date* (``YYYY-MM-DD``): the newest ``fundamentals_history``
        row whose ``as_of`` day is on or before it. ``None`` when no row was
        cached by then.

        Used by the point-in-time audit's ``as_of`` mode
        (``validation/pit_fundamentals.py``). Compares the first 10 characters
        of ``as_of`` so a timestamp-format row is judged by its day, the same
        granularity as the decision date. Read-only; a DB error propagates so
        the caller can report the audit as unverifiable rather than "no row".
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                """
                SELECT as_of, report_date, raw_json
                FROM fundamentals_history
                WHERE symbol = ? AND substr(as_of, 1, 10) <= ?
                ORDER BY as_of DESC
                LIMIT 1
                """,
                (symbol.upper(), str(decision_date)[:10]),
            ).fetchone()
        if row is None:
            return None
        return row[0], (row[1] or None), (row[2] or None)

    def get_pit_report_dates(
        self, symbol: str, *, source: str = "edgar", since: Optional[str] = None,
        priced_only: bool = False,
    ) -> set:
        """Return the SET of stored ``report_date`` values for *symbol* from one
        *source* (default ``"edgar"``), optionally limited to ``report_date >= since``.

        Powers the backfill's incremental skip: a filed date already in this set
        can be skipped (its ``(symbol, as_of=report_date)`` row already exists and
        ``upsert_fundamentals_pit`` is idempotent on that key), while restatements
        and a widened ``--since`` produce dates NOT in the set and are processed.

        Deliberately a SET scoped to one ``source`` — NOT a ``MAX(report_date)``.
        ``fundamentals_history`` is shared by three writers (``edgar`` /
        ``yahoo_computed`` / ``audit_injection``); a MAX-based skip would (a) mix
        sources and (b) silently drop history whenever ``--since`` widens past a
        prior run's max. This can therefore only ever remove a redundant refetch,
        never change WHICH rows land.

        ``priced_only`` keeps only rows that carry a ``market_cap``, so the
        backfill can redo a row it stored before that day's price was known.

        Returns ``set()`` on any error (CONSTRAINT #6) → the caller processes every
        date = today's behavior. A broken skip costs time, never rows.
        """
        try:
            params: list = [symbol.upper(), source]
            sql = (
                "SELECT DISTINCT report_date FROM fundamentals_history "
                "WHERE symbol = ? AND source = ? AND report_date IS NOT NULL"
            )
            if since:
                sql += " AND report_date >= ?"
                params.append(since)
            if priced_only:
                sql += " AND market_cap IS NOT NULL"
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(sql, tuple(params)).fetchall()
            return {r[0] for r in rows if r and r[0]}
        except Exception as exc:
            logger.debug(
                "get_pit_report_dates(%s, source=%s) failed: %s", symbol, source, exc,
            )
            return set()

    def _upsert_fundamentals(
        self,
        symbol: str,
        typed: Dict[str, float],
        raw: Dict[str, Any],
        source: str,
    ) -> None:
        """INSERT OR REPLACE one fundamentals row for (symbol, today)."""
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        now_ts = self._now_utc_iso()
        raw_json_str = json.dumps(raw, default=str)
        report_date_str = self._extract_report_date_str(raw)

        def _db_val(v: float):
            """Convert NaN → None so SQLite stores NULL, not 'nan' text."""
            if isinstance(v, float) and math.isnan(v):
                return None
            return v

        from db_config import session_scope, get_dbapi_connection
        with self._lock:
            with session_scope(self.Session) as session:
                raw_conn = session.connection().connection
                conn = get_dbapi_connection(raw_conn)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fundamentals_history
                        (symbol, as_of, pe_ratio, pb_ratio, roe, dividend_yield,
                         market_cap, eps, operating_margin, debt_to_equity,
                         raw_json, report_date, source, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        symbol,
                        today_str,
                        _db_val(typed.get("pe_ratio", float("nan"))),
                        _db_val(typed.get("pb_ratio", float("nan"))),
                        _db_val(typed.get("roe", float("nan"))),
                        _db_val(typed.get("dividend_yield", float("nan"))),
                        _db_val(typed.get("market_cap", float("nan"))),
                        _db_val(typed.get("eps", float("nan"))),
                        _db_val(typed.get("operating_margin", float("nan"))),
                        _db_val(typed.get("debt_to_equity", float("nan"))),
                        raw_json_str,
                        report_date_str,
                        source,
                        now_ts,
                    ),
                )
        logger.debug(
            "HistoricalStore: upserted fundamentals for %s (as_of=%s, report_date=%s).",
            symbol, today_str, report_date_str,
        )

    @staticmethod
    def _extract_report_date_str(raw: Dict[str, Any]) -> Optional[str]:
        """Best-effort extraction of a genuine report/quarter-end date (ISO
        string) from the raw provider payload, for persistence in the
        ``fundamentals_history.report_date`` column.

        Delegates to ``validation.pit_fundamentals._extract_report_date``
        (imported lazily to avoid a module-load-order dependency between
        ``data/`` and ``validation/``) so the date-recovery logic lives in
        exactly one place. Returns ``None`` (never fabricated) when the
        payload carries no usable date field — this is the expected,
        common case for vendor payloads that carry no report date and is NOT an error.
        """
        try:
            from validation.pit_fundamentals import _extract_report_date
            report_d, _source_key = _extract_report_date(raw or {})
            return report_d.isoformat() if report_d is not None else None
        except Exception as exc:
            logger.debug("HistoricalStore: report_date extraction failed: %s", exc)
            return None

    # ─────────────────────────────────────────────────────────────────────────
    # Private implementation helpers — macro (Phase 3)
    # ─────────────────────────────────────────────────────────────────────────

    def _read_macro_series(self, series_id: str) -> pd.DataFrame:
        """Return (date, value) rows for *series_id* with a REAL observation,
        as a DataFrame.

        ``macro_history`` stores one row per calendar day per series (a dense
        skeleton), with ``value=NULL`` on days FRED has no observation for
        (a monthly series like UNRATE, or a genuine gap in a daily one like
        BAMLH0A0HYM2). Rows with ``value IS NULL`` are excluded here rather
        than returned as NaN — this is the single read path ``get_macro()``
        goes through (its only two call sites are both in this class), so
        filtering here fixes every consumer at once. Downstream, both
        ``_reconstruct_macro_regime_series``'s Sahm-rule
        ``.rolling(window=3)`` (needs 3 consecutive REAL monthly UNRATE
        observations, not 3 consecutive calendar-day rows) and
        ``_asof_align``'s ``merge_asof(direction="backward")`` (must forward-
        fill from the nearest REAL prior value, not match onto a NULL
        placeholder row and propagate NaN) require a sparse, gap-free series
        of real observations, not a dense one padded with NaN.
        """
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                """
                SELECT date, value
                FROM macro_history
                WHERE series_id = ? AND value IS NOT NULL
                ORDER BY date ASC
                """,
                (series_id,),
            ).fetchall()
        if not rows:
            return pd.DataFrame(columns=["date", "value"])
        return pd.DataFrame(rows, columns=["date", "value"])

    def _macro_pending_observation_date(self, series_id: str) -> Optional[str]:
        """Return the date of *series_id*'s trailing NULL row when it looks like
        an observation FRED has not published yet, else None.

        Pending means: the newest stored row has ``value IS NULL`` and the
        series' last real value is at most ``_MACRO_PENDING_MAX_GAP_DAYS``
        calendar days older (a daily series). A monthly series' trailing NULL
        rows, a series with no real value at all, or a read error return None,
        so the normal ``MACRO_REFRESH_HOURS`` window applies unchanged.
        """
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    """
                    SELECT MAX(date),
                           MAX(CASE WHEN value IS NOT NULL THEN date END)
                    FROM macro_history WHERE series_id = ?
                    """,
                    (series_id,),
                ).fetchone()
            if not row or not row[0] or not row[1]:
                return None
            newest, newest_real = str(row[0]), str(row[1])
            if newest_real >= newest:
                return None
            gap_days = (
                datetime.fromisoformat(newest[:10]) - datetime.fromisoformat(newest_real[:10])
            ).days
            if 0 < gap_days <= _MACRO_PENDING_MAX_GAP_DAYS:
                return newest[:10]
            return None
        except Exception as exc:  # noqa: BLE001 -- a hint only; never block the read
            logger.debug(
                "HistoricalStore._macro_pending_observation_date(%s) failed: %s",
                series_id, exc,
            )
            return None

    def _macro_incremental_start(self) -> Optional[str]:
        """``YYYY-MM-DD`` to pass FRED as ``observation_start`` for an incremental
        top-up, or None for a full-history pull.

        None when a required series (``FRED_MACRO_HISTORY_SERIES`` minus the
        optional ones) has no real row yet, when the oldest ``fetched_at`` in the
        table is more than ``_MACRO_FULL_REFRESH_DAYS`` old (see that constant),
        when no series is live, or on any read error. Otherwise the earliest
        ``newest real observation - _MACRO_REVISION_OVERLAP_DAYS`` among the live
        series (newest real value within ``_MACRO_LIVE_SERIES_MAX_AGE_DAYS``). One
        start for every series keeps the fetched frame dense inside the window, so
        the INSERT OR REPLACE upsert never writes NaN over a stored real value.
        """
        try:
            from data_engine import FRED_MACRO_HISTORY_OPTIONAL_SERIES, FRED_MACRO_HISTORY_SERIES

            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    """
                    SELECT series_id,
                           MAX(CASE WHEN value IS NOT NULL THEN date END),
                           MIN(fetched_at)
                    FROM macro_history GROUP BY series_id
                    """
                ).fetchall()
            by_series = {str(r[0]): (r[1], r[2]) for r in rows}
            now = datetime.now(timezone.utc)
            live_starts = []
            for sid in FRED_MACRO_HISTORY_SERIES:
                last_real, oldest_fetch = by_series.get(sid, (None, None))
                if last_real is None:
                    if sid in FRED_MACRO_HISTORY_OPTIONAL_SERIES:
                        continue  # never fetched (FRED fails it): not a reason to pull everything
                    return None
                fetched = datetime.fromisoformat(str(oldest_fetch))
                if fetched.tzinfo is None:
                    fetched = fetched.replace(tzinfo=timezone.utc)
                if (now - fetched).days > _MACRO_FULL_REFRESH_DAYS:
                    return None
                last_day = datetime.fromisoformat(str(last_real)[:10]).replace(tzinfo=timezone.utc)
                if (now - last_day).days <= _MACRO_LIVE_SERIES_MAX_AGE_DAYS:
                    live_starts.append(last_day - timedelta(days=_MACRO_REVISION_OVERLAP_DAYS))
            if not live_starts:
                return None
            return min(live_starts).strftime("%Y-%m-%d")
        except Exception as exc:  # noqa: BLE001 -- fall back to the full pull (CONSTRAINT #6)
            logger.debug(
                "HistoricalStore._macro_incremental_start failed: %s; full macro pull.", exc,
            )
            return None

    @staticmethod
    def _fetch_macro_frame(data_engine, observation_start: Optional[str]):
        """``data_engine.fetch_macro_history`` with ``observation_start`` when the
        engine accepts it (the real ``DataEngine`` does); an engine without the
        parameter (a test stand-in, an export shim) is called plainly and returns
        its full frame, which the upsert handles the same way."""
        if observation_start is not None:
            try:
                params = inspect.signature(data_engine.fetch_macro_history).parameters
            except (TypeError, ValueError):
                params = {}
            if "observation_start" in params:
                return data_engine.fetch_macro_history(observation_start=observation_start)
        return data_engine.fetch_macro_history()

    def _latest_macro_fetched_at(self, series_id: str) -> Optional[str]:
        """Return the MAX(fetched_at) ISO string for *series_id*, or None."""
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT MAX(fetched_at) FROM macro_history WHERE series_id = ?",
                (series_id,),
            ).fetchone()
        return row[0] if row else None

    def _upsert_macro(self, macro_df: pd.DataFrame, source: str) -> None:
        """Upsert all columns of *macro_df* as separate series into macro_history.

        ``macro_df`` must have a DatetimeIndex and one column per FRED series
        (matching the shape returned by ``DataEngine.fetch_macro_history()``).
        NaN values are stored as NULL; rows with an all-NaN date are skipped.
        """
        now_ts = self._now_utc_iso()
        rows = []

        # F-03 FIX: Replace iterrows() with vectorized column-wise extraction
        # (similar to _upsert_bars) for a ~10x speedup on large macro DataFrames.
        # DatetimeIndex.strftime() does NOT raise on a NaT entry the way the
        # old per-element pd.Timestamp(ts).strftime() did -- it silently
        # yields float("nan") instead, which would otherwise flow all the
        # way into the DB as a NULL/garbage date. Fail fast here instead, matching
        # the previous per-row behavior.
        if pd.isna(macro_df.index).any():
            raise ValueError("NaTType does not support strftime")
        dates = pd.to_datetime(macro_df.index).strftime("%Y-%m-%d").tolist()
        for col in macro_df.columns:
            for date_str, val in zip(dates, macro_df[col].to_numpy()):
                # _float_or_none() (not a bare isinstance(val, float) check) so a
                # NaN in a narrower-than-float64 column (e.g. float32) -- which
                # iterrows() used to upcast to float64 before this NaN check ever
                # ran -- still stores as NULL instead of a literal NaN.
                db_val = _float_or_none(val)
                rows.append((col, date_str, db_val, source, now_ts))

        if not rows:
            return
        from db_config import session_scope, get_dbapi_connection
        with self._lock:
            with session_scope(self.Session) as session:
                raw_conn = session.connection().connection
                conn = get_dbapi_connection(raw_conn)
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO macro_history
                        (series_id, date, value, source, fetched_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        logger.debug(
            "HistoricalStore: upserted %d macro rows (series: %s).",
            len(rows), list(macro_df.columns),
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — news_history (forward-archive only)
    # ─────────────────────────────────────────────────────────────────────────

    def save_news_sentiment(
        self,
        scores: Dict[str, float],
        as_of: datetime,
        source: str = "finbert",
    ) -> None:
        """Persist one cycle's live news-sentiment scores, one row per symbol.

        Forward-archive only (see the ``news_history`` DDL comment above) —
        no reader exists yet. Dead-letter resilient (CONSTRAINT #6): any
        failure is logged and swallowed so a write here can never block the
        live pipeline that computed these scores.
        """
        if not scores:
            return
        try:
            date_str = pd.Timestamp(as_of).strftime("%Y-%m-%d")
            now_ts = self._now_utc_iso()
            rows = [
                (symbol, date_str, None if (isinstance(score, float) and math.isnan(score)) else float(score), source, now_ts)
                for symbol, score in scores.items()
            ]
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO news_history
                            (symbol, as_of, score, source, fetched_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
            logger.debug(
                "HistoricalStore: upserted %d news_history rows (as_of=%s).",
                len(rows), date_str,
            )
        except Exception as exc:
            logger.warning("HistoricalStore.save_news_sentiment failed: %s", exc)

    def get_news_sentiment_history(
        self,
        symbol: str,
        lookback_days: Optional[int] = None,
    ) -> pd.Series:
        """Return a tz-naive date-indexed Series of archived ``news_history``
        scores for *symbol* — the read-only counterpart of
        ``save_news_sentiment``.

        Unlike ``get_macro``, there is no live top-up here: ``news_history``
        is forward-archive only (see its DDL comment) — there is nothing to
        "fetch" for a past date that wasn't captured when it happened, so
        this is a plain read.

        A row's ``score`` is ``NULL`` (→ ``NaN`` here) exactly when
        ``signals/news_catalyst.py``'s ``NewsCatalystSignal.pre_compute()``
        had a genuine fetch/scoring failure or zero headlines that day (its
        ``_news_archive_scores`` split) — preserved as ``NaN``, never
        coerced to ``0.0`` (CONSTRAINT #4). A caller building a chart from
        this series must treat a ``NaN`` point as a real gap (skip it),
        never plot it as zero sentiment.

        Parameters
        ----------
        symbol:
            Ticker symbol (case-insensitive).
        lookback_days:
            If provided, only rows from the last *lookback_days* days are
            returned.

        Returns
        -------
        pd.Series
            tz-naive DatetimeIndex, float values (``NaN`` for archived
            "no data" rows). Empty Series when the symbol has no archived
            history at all, or on any DB error (CONSTRAINT #6 — never
            raises).
        """
        sym = str(symbol or "").upper().strip()
        if not sym:
            return pd.Series(dtype=float, name=symbol)
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    rows = conn.execute(
                        """
                        SELECT as_of, score
                        FROM news_history
                        WHERE symbol = ?
                        ORDER BY as_of ASC
                        """,
                        (sym,),
                    ).fetchall()

            if not rows:
                return pd.Series(dtype=float, name=sym)

            dates = [r[0] for r in rows]
            values = [float("nan") if r[1] is None else float(r[1]) for r in rows]
            series = pd.Series(values, index=pd.DatetimeIndex(dates), name=sym)
            series.index = series.index.tz_localize(None)
            series = series.sort_index()

            if lookback_days is not None and lookback_days > 0:
                cutoff = pd.Timestamp.now(tz=None) - pd.Timedelta(days=lookback_days)
                series = series[series.index >= cutoff]

            return series
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_news_sentiment_history(%s) failed: %s", sym, exc
            )
            return pd.Series(dtype=float, name=sym)

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — finbert_score_cache (FinBERT local batch inference)
    # ─────────────────────────────────────────────────────────────────────────

    def get_finbert_score(self, content_hash: str) -> Optional[Dict[str, float]]:
        """Return ``{"positive": p, "neutral": n, "negative": g}`` for a
        previously-scored headline, or ``None`` on a cache miss OR any read
        failure.

        Dead-letter resilient (CONSTRAINT #6): a DB read failure degrades to
        ``None`` (treated by the caller identically to "not cached yet"),
        never raises. ``content_hash`` is
        ``signals.news_catalyst._content_hash(headline)`` -- a SHA-256 digest
        of the raw headline text (see the ``finbert_score_cache`` DDL comment
        for why a content-hash lookup carries no lookahead risk).
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    row = conn.execute(
                        "SELECT positive, neutral, negative FROM finbert_score_cache "
                        "WHERE content_hash = ?",
                        (content_hash,),
                    ).fetchone()
            if row is None or row[0] is None or row[1] is None or row[2] is None:
                # A row with any NULL column is malformed (partial write,
                # manual edit, future write-path regression) -- treat it
                # identically to a cache miss so the caller re-scores fresh,
                # rather than fabricating a 0.0 for the missing component(s)
                # (CONSTRAINT #4). The only writer, save_finbert_scores(),
                # never writes a NULL, so this guards against future writers.
                return None
            return {
                "positive": float(row[0]),
                "neutral": float(row[1]),
                "negative": float(row[2]),
            }
        except Exception as exc:
            logger.warning("HistoricalStore.get_finbert_score failed: %s", exc)
            return None

    def get_finbert_scores(self, content_hashes: Iterable[str]) -> Dict[str, Dict[str, float]]:
        """Batched :meth:`get_finbert_score`: ``{content_hash: {"positive",
        "neutral", "negative"}}`` for every hash that has a complete cached
        row, in chunked (<= 500) ``IN (...)`` SELECTs. A missing hash or a row
        with any NULL column is simply absent (a miss, never a fabricated
        0.0 -- CONSTRAINT #4). Any read failure returns ``{}`` (CONSTRAINT #6),
        which the caller treats as "nothing cached"."""
        hashes = list(dict.fromkeys(h for h in content_hashes if h))
        if not hashes:
            return {}
        out: Dict[str, Dict[str, float]] = {}
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    for start in range(0, len(hashes), 500):
                        chunk = hashes[start:start + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            "SELECT content_hash, positive, neutral, negative "
                            "FROM finbert_score_cache "
                            f"WHERE content_hash IN ({placeholders})",  # nosec B608 - only ? placeholders interpolated
                            tuple(chunk),
                        ).fetchall()
                        for row in rows:
                            if row[1] is None or row[2] is None or row[3] is None:
                                continue
                            out[str(row[0])] = {
                                "positive": float(row[1]),
                                "neutral": float(row[2]),
                                "negative": float(row[3]),
                            }
            return out
        except Exception as exc:
            logger.warning("HistoricalStore.get_finbert_scores failed: %s", exc)
            return {}

    def save_finbert_scores(self, scores: Dict[str, Dict[str, Any]]) -> None:
        """Persist a batch of freshly-scored headlines, one row per
        ``content_hash``.

        ``scores`` maps ``content_hash -> {"positive": .., "neutral": ..,
        "negative": .., "headline_snippet": ..}`` (``headline_snippet`` is
        optional, purely for human debugging -- never read back
        programmatically). Idempotent overwrite (``INSERT OR REPLACE``): a
        repeat score for the same content hash (e.g. a race between two
        concurrent cycles) simply refreshes ``scored_at``. Dead-letter
        resilient (CONSTRAINT #6): any write failure is logged and swallowed
        so a cache-write failure can never block the live scoring pipeline
        that already computed these scores.
        """
        if not scores:
            return
        try:
            now_ts = self._now_utc_iso()
            rows = [
                (
                    content_hash,
                    str(entry.get("headline_snippet", ""))[:200] or None,
                    float(entry.get("positive", 0.0)),
                    float(entry.get("neutral", 0.0)),
                    float(entry.get("negative", 0.0)),
                    now_ts,
                )
                for content_hash, entry in scores.items()
            ]
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO finbert_score_cache
                            (content_hash, headline_snippet, positive, neutral, negative, scored_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
            logger.debug(
                "HistoricalStore: upserted %d finbert_score_cache rows.", len(rows)
            )
        except Exception as exc:
            logger.warning("HistoricalStore.save_finbert_scores failed: %s", exc)

    def count_finbert_scores(self, since: Optional[datetime] = None) -> int:
        """Return the number of rows in ``finbert_score_cache``, optionally
        restricted to ``scored_at >= since``.

        Uses the exact same raw-connection read pattern as
        :meth:`get_finbert_score` (``session_scope`` + ``get_dbapi_connection``,
        under ``self._lock``). Dead-letter resilient (CONSTRAINT #6): returns
        ``0`` and logs a WARNING on any DB error, never raises.
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    if since is not None:
                        row = conn.execute(
                            "SELECT COUNT(*) FROM finbert_score_cache WHERE scored_at >= ?",
                            (since.isoformat(),),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT COUNT(*) FROM finbert_score_cache"
                        ).fetchone()
            return int(row[0]) if row is not None and row[0] is not None else 0
        except Exception as exc:
            logger.warning("HistoricalStore.count_finbert_scores failed: %s", exc)
            return 0

    # ─────────────────────────────────────────────────────────────────────────
    # Shared helper — NaN/inf -> NULL for REAL columns
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _nan_to_null(value: Any) -> Optional[float]:
        """Coerce a float to ``None`` when it is NaN/inf, else to ``float``.

        SQLite has no NaN literal, so an unreported field is stored as NULL and
        read back as NaN. Writing 0.0 instead would fabricate a measurement
        (CONSTRAINT #4) — a zero weight and an unreported weight are different
        facts.
        """
        if value is None:
            return None
        try:
            as_float = float(value)
        except (TypeError, ValueError):
            return None
        if math.isnan(as_float) or math.isinf(as_float):
            return None
        return as_float

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — FMP feeds (analyst / earnings / insider / sector)
    #
    # Scaffolding for the Financial Modeling Prep integration: the tables and
    # these accessors exist, but nothing in the platform writes to them until
    # the corresponding ``pipeline/production_steps.py::_apply_fmp_*`` bodies
    # are filled in. Every method follows this module's house rules — per-call
    # try/except, an empty sentinel (``0``/``[]``/``{}``/``None``) on ANY
    # failure and NEVER a raise (CONSTRAINT #6), and NULL rather than 0.0 for
    # an unreported figure (CONSTRAINT #4, via ``_nan_to_null``).
    # ─────────────────────────────────────────────────────────────────────────

    def upsert_analyst_snapshot(
        self,
        symbol: str,
        as_of: str,
        *,
        target_consensus: Optional[float] = None,
        target_median: Optional[float] = None,
        target_high: Optional[float] = None,
        target_low: Optional[float] = None,
        grade_score: Optional[float] = None,
        source: Optional[str] = None,
        grade_strong_buy: Optional[int] = None,
        grade_buy: Optional[int] = None,
        grade_hold: Optional[int] = None,
        grade_sell: Optional[int] = None,
        grade_strong_sell: Optional[int] = None,
        grade_consensus: Optional[str] = None,
    ) -> int:
        """Archive ONE cycle's analyst consensus observation for *symbol*.

        Forward-archive only — see the ``analyst_history`` DDL comment for why
        this table can never be backfilled honestly (FMP serves only the
        current consensus, and targets get revised).

        ``as_of`` is OUR observation date (``YYYY-MM-DD``), not a vendor
        revision date. ``INSERT OR REPLACE`` on ``(symbol, as_of)`` so a second
        cycle on the same day refreshes rather than duplicating.

        The optional ``grade_*`` arguments are the raw FMP grade counts and the
        consensus label from the same download (``None`` = not reported, never
        0). A count that is negative, non-integral or non-finite is stored as
        NULL.

        Returns 1 on write, 0 on skip or ANY failure (CONSTRAINT #6).
        """
        sym = (symbol or "").strip().upper()
        as_of_str = str(as_of or "").strip()
        if not sym or not as_of_str:
            return 0
        counts = tuple(
            self._clean_count(v)
            for v in (grade_strong_buy, grade_buy, grade_hold, grade_sell, grade_strong_sell)
        )
        label = str(grade_consensus).strip()[:40] if grade_consensus else None
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    base = (
                        sym,
                        as_of_str,
                        self._nan_to_null(target_consensus),
                        self._nan_to_null(target_median),
                        self._nan_to_null(target_high),
                        self._nan_to_null(target_low),
                        self._nan_to_null(grade_score),
                        str(source) if source else None,
                        self._now_utc_iso(),
                    )
                    if self._analyst_grade_columns_present(conn) or self._retry_analyst_grade_migration(conn):
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO analyst_history
                                (symbol, as_of, target_consensus, target_median,
                                 target_high, target_low, grade_score, source, fetched_at,
                                 grade_strong_buy, grade_buy, grade_hold, grade_sell,
                                 grade_strong_sell, grade_consensus)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            base + counts + (label,),
                        )
                    else:
                        # Migration failed (read-only/locked DB): keep the
                        # archive growing with the legacy columns, say once
                        # per DB that the counts are being dropped.
                        db_key = str(getattr(self.engine, "url", "") or id(self))
                        if (any(c is not None for c in counts) or label) \
                                and db_key not in self._grade_counts_drop_logged:
                            self._grade_counts_drop_logged.add(db_key)
                            logger.warning(
                                "HistoricalStore: analyst_history has no grade columns (migration "
                                "failed); the grade counts of %s are NOT stored until it succeeds "
                                "(retried every %.0f s).", sym, self._GRADE_MIGRATION_RETRY_SECONDS,
                            )
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO analyst_history
                                (symbol, as_of, target_consensus, target_median,
                                 target_high, target_low, grade_score, source, fetched_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            base,
                        )
            return 1
        except Exception as exc:
            logger.warning(
                "HistoricalStore.upsert_analyst_snapshot(%s) failed: %s", sym, exc
            )
            self._safe_rollback()
            return 0

    @staticmethod
    def _clean_count(raw: Any) -> Optional[int]:
        """A non-negative whole number or ``None`` (never 0 for a gap)."""
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if val != val or val in (float("inf"), float("-inf")):
            return None
        if val < 0 or abs(val - round(val)) > 1e-9:
            return None
        return int(round(val))

    @staticmethod
    def _analyst_grade_columns_present(conn: Any) -> bool:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(analyst_history)").fetchall()}
        return all(name in cols for name, _t in _ANALYST_HISTORY_GRADE_COLUMNS)

    def get_analyst_grade_history(
        self, symbol: str, *, as_of: Optional[str] = None, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Archived analyst observations of *symbol* WITH the raw grade counts
        and FMP consensus label, oldest first (``as_of ASC``).

        ``as_of`` keeps rows dated ``<=`` the cutoff (point-in-time); ``limit``
        keeps the NEWEST ``limit`` rows (still returned oldest first). ``[]``
        when the grade columns are absent (a DB the daemon has not migrated
        yet, e.g. a read-only reader) or on ANY failure (CONSTRAINT #6).
        ``get_analyst_snapshot`` is deliberately separate and unchanged so the
        dashboard read never depends on the migration.
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            return []
        try:
            from db_config import session_scope, get_dbapi_connection

            params: List[Any] = [sym]
            date_clause = ""
            if as_of:
                date_clause = " AND as_of <= ?"
                params.append(str(as_of))
            limit_clause = ""
            if limit is not None and int(limit) > 0:
                limit_clause = " LIMIT ?"
                params.append(int(limit))
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    if not self._analyst_grade_columns_present(conn):
                        return []
                    rows = conn.execute(
                        "SELECT symbol, as_of, fetched_at, target_consensus, target_median, "
                        "target_high, target_low, grade_score, grade_strong_buy, grade_buy, "
                        "grade_hold, grade_sell, grade_strong_sell, grade_consensus, source "
                        f"FROM analyst_history WHERE symbol = ?{date_clause} "
                        f"ORDER BY as_of DESC{limit_clause}",  # nosec B608
                        tuple(params),
                    ).fetchall()
            keys = (
                "symbol", "as_of", "fetched_at", "target_consensus", "target_median",
                "target_high", "target_low", "grade_score", "grade_strong_buy", "grade_buy",
                "grade_hold", "grade_sell", "grade_strong_sell", "grade_consensus", "source",
            )
            return [dict(zip(keys, r, strict=True)) for r in reversed(rows)]
        except Exception as exc:
            logger.warning("HistoricalStore.get_analyst_grade_history(%s) failed: %s", sym, exc)
            return []

    def analyst_symbols_with_grade_counts(self) -> List[str]:
        """Symbols with at least one archived row carrying all five grade
        counts (the report's default universe on the daemon side). ``[]`` when
        the columns are absent or on ANY failure (CONSTRAINT #6)."""
        try:
            from db_config import session_scope, get_dbapi_connection

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    if not self._analyst_grade_columns_present(conn):
                        return []
                    rows = conn.execute(
                        "SELECT DISTINCT symbol FROM analyst_history "
                        "WHERE grade_strong_buy IS NOT NULL AND grade_buy IS NOT NULL "
                        "AND grade_hold IS NOT NULL AND grade_sell IS NOT NULL "
                        "AND grade_strong_sell IS NOT NULL"
                    ).fetchall()
            return sorted(r[0] for r in rows if r[0])
        except Exception as exc:
            logger.warning("HistoricalStore.analyst_symbols_with_grade_counts failed: %s", exc)
            return []

    def get_analyst_snapshot(
        self, symbol: str, *, as_of: Optional[str] = None
    ) -> Dict[str, Any]:
        """Return the most recent archived analyst observation for *symbol*.

        With ``as_of`` supplied, rows dated AFTER the cutoff are excluded — the
        storage-layer half of the causality contract. With ``as_of=None`` the newest row is returned.

        ``{}`` when nothing is archived OR on any read failure (CONSTRAINT #6).
        Unreported figures come back as ``None`` (the caller rehydrates to NaN,
        never 0.0).
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            return {}
        try:
            from db_config import session_scope, get_dbapi_connection

            params: List[Any] = [sym]
            date_clause = ""
            if as_of:
                date_clause = " AND as_of <= ?"
                params.append(str(as_of))

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    row = conn.execute(
                        "SELECT symbol, as_of, target_consensus, target_median, "
                        "target_high, target_low, grade_score, source, fetched_at "
                        f"FROM analyst_history WHERE symbol = ?{date_clause} "
                        "ORDER BY as_of DESC LIMIT 1",  # nosec B608
                        tuple(params),
                    ).fetchone()
            if not row:
                return {}
            return {
                "symbol": row[0],
                "as_of": row[1],
                "target_consensus": row[2],
                "target_median": row[3],
                "target_high": row[4],
                "target_low": row[5],
                "grade_score": row[6],
                "source": row[7],
                "fetched_at": row[8],
            }
        except Exception as exc:
            logger.warning("HistoricalStore.get_analyst_snapshot(%s) failed: %s", sym, exc)
            return {}

    def latest_analyst_as_of(self, symbol: str) -> Optional[str]:
        """Most recent archived ``as_of`` for *symbol*, for the cadence check.

        Deliberately unfiltered by any cutoff — this answers "how current is
        the archive", which the ``FMP_ANALYST_REFRESH_HOURS`` gate uses to
        decide whether to spend a request. ``None`` when nothing is stored OR
        on any read failure (CONSTRAINT #6).
        """
        return self._latest_scalar(
            "SELECT MAX(as_of) FROM analyst_history WHERE symbol = ?",
            (symbol or "").strip().upper(),
            label="latest_analyst_as_of",
        )

    def analyst_latest_status(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Newest archived row's ``as_of`` / ``fetched_at`` / ``source`` per symbol.

        One batched read for the whole universe (chunked under SQLite's
        variable limit), so the analyst cadence gate costs one query instead
        of one per symbol. Symbols with no row are absent from the result.
        ``{}`` on any read failure (CONSTRAINT #6): the caller then treats every
        symbol as never fetched, which only costs requests, never fabricates data.
        """
        syms = sorted({(s or "").strip().upper() for s in (symbols or []) if (s or "").strip()})
        if not syms:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        try:
            from db_config import session_scope, get_dbapi_connection

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    for i in range(0, len(syms), 500):
                        chunk = syms[i:i + 500]
                        marks = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            "SELECT a.symbol, a.as_of, a.fetched_at, a.source "
                            "FROM analyst_history a JOIN ("
                            "SELECT symbol, MAX(as_of) AS m FROM analyst_history "
                            f"WHERE symbol IN ({marks}) GROUP BY symbol"  # nosec B608
                            ") b ON a.symbol = b.symbol AND a.as_of = b.m",
                            tuple(chunk),
                        ).fetchall()
                        for sym, as_of, fetched_at, source in rows:
                            out[str(sym)] = {
                                "as_of": as_of,
                                "fetched_at": fetched_at,
                                "source": source,
                            }
            return out
        except Exception as exc:
            logger.warning("HistoricalStore.analyst_latest_status failed: %s", exc)
            return {}

    def analyst_latest_snapshots(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Newest archived observation per symbol, in ``get_analyst_snapshot``'s shape.

        The batched twin of :meth:`get_analyst_snapshot` (``as_of=None``): one
        locked read for the whole universe (chunked under SQLite's variable
        limit) instead of one locked query per symbol. ``PRIMARY KEY (symbol,
        as_of)`` makes the ``MAX(as_of)`` join return exactly the row that
        ``ORDER BY as_of DESC LIMIT 1`` does, and each value is the same dict
        (same nine keys, unreported figures ``None``, never 0.0). Symbols with no
        row are absent.

        ``{}`` on any read failure (CONSTRAINT #6), partial chunks discarded.
        ``{}`` is also what an archive with no row for any symbol returns, so a
        caller must not read an empty result as "nothing archived": it falls back
        to ``get_analyst_snapshot`` per symbol, which costs queries and never
        invents or drops a value.
        """
        syms = sorted({(s or "").strip().upper() for s in (symbols or []) if (s or "").strip()})
        if not syms:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        try:
            from db_config import session_scope, get_dbapi_connection

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    for i in range(0, len(syms), 500):
                        chunk = syms[i:i + 500]
                        marks = ",".join("?" for _ in chunk)
                        rows = conn.execute(
                            "SELECT a.symbol, a.as_of, a.target_consensus, a.target_median, "
                            "a.target_high, a.target_low, a.grade_score, a.source, a.fetched_at "
                            "FROM analyst_history a JOIN ("
                            "SELECT symbol, MAX(as_of) AS m FROM analyst_history "
                            f"WHERE symbol IN ({marks}) GROUP BY symbol"  # nosec B608
                            ") b ON a.symbol = b.symbol AND a.as_of = b.m",
                            tuple(chunk),
                        ).fetchall()
                        for row in rows:
                            out[str(row[0])] = {
                                "symbol": row[0],
                                "as_of": row[1],
                                "target_consensus": row[2],
                                "target_median": row[3],
                                "target_high": row[4],
                                "target_low": row[5],
                                "grade_score": row[6],
                                "source": row[7],
                                "fetched_at": row[8],
                            }
            return out
        except Exception as exc:
            logger.warning("HistoricalStore.analyst_latest_snapshots failed: %s", exc)
            return {}

    def upsert_earnings_events(self, rows: List[Dict[str, Any]]) -> int:
        """Persist a batch of earnings-calendar rows.

        Each dict may carry ``symbol``, ``event_date``, ``eps_actual``,
        ``eps_estimated``, ``revenue_actual``, ``revenue_estimated``,
        ``last_updated``, ``source``. A row missing ``symbol`` or
        ``event_date`` is SKIPPED (no PK anchor => it could never be
        causality-filtered on read), not defaulted.

        A FUTURE-dated row with ``eps_actual=None`` is expected and correct —
        see the DDL comment. ``None``/NaN actuals are stored as SQL NULL and
        must never be read back as 0.0 (CONSTRAINT #4).

        ``last_updated`` is the vendor's own revision stamp, persisted verbatim
        to make a future point-in-time replay possible. It is an imperfect
        defense (a backfilled actual with a stale stamp defeats it) — this is
        not a PIT guarantee.

        Returns the number of rows written, or 0 on ANY failure.
        """
        if not rows:
            return 0
        try:
            now_ts = self._now_utc_iso()
            prepared: List[tuple] = []
            for row in rows:
                sym = str(row.get("symbol") or "").strip().upper()
                event_date = str(row.get("event_date") or "").strip()
                if not sym or not event_date:
                    continue
                prepared.append(
                    (
                        sym,
                        event_date,
                        self._nan_to_null(row.get("eps_actual")),
                        self._nan_to_null(row.get("eps_estimated")),
                        self._nan_to_null(row.get("revenue_actual")),
                        self._nan_to_null(row.get("revenue_estimated")),
                        str(row["last_updated"]) if row.get("last_updated") else None,
                        str(row["source"]) if row.get("source") else None,
                        now_ts,
                    )
                )
            if not prepared:
                return 0

            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO earnings_events
                            (symbol, event_date, eps_actual, eps_estimated,
                             revenue_actual, revenue_estimated, last_updated,
                             source, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        prepared,
                    )
            logger.debug("HistoricalStore: upserted %d earnings_events rows.", len(prepared))
            return len(prepared)
        except Exception as exc:
            logger.warning("HistoricalStore.upsert_earnings_events failed: %s", exc)
            self._safe_rollback()
            return 0

    def get_earnings_events(
        self,
        symbol: str,
        *,
        on_or_before: Optional[str] = None,
        after: Optional[str] = None,
        actuals_only: bool = False,
        limit: Optional[int] = None,
        prefer_latest_fetch: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return *symbol*'s stored earnings events, newest first.

        ``prefer_latest_fetch`` (only with ``after``) puts the rows the
        symbol's most recent fetch wrote first, so with ``limit=1`` a date the
        company has since moved (an older row the vendor no longer lists) is
        not returned as the next date. When that fetch listed no later date
        (for example only the no-data sentinel) the stored date still comes
        back. History reads leave it off: they need every row.

        The two date filters are deliberately separate rather than one
        as-of cutoff, because the two legitimate reads have OPPOSITE
        directions (see the DDL comment):

        * ``on_or_before=<as_of>`` + ``actuals_only=True`` — the trailing
          surprise read. BOTH filters, never the date filter alone: a vendor
          bug populating an actual on a future row would otherwise slip
          through.
        * ``after=<as_of>`` — the next-scheduled-date read. A publicly
          announced future date is not lookahead; the RESULT would be.

        ``[]`` on an empty table OR any read failure (CONSTRAINT #6). Every
        unreported numeric field comes back ``None``, never 0.0.
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            return []
        try:
            from db_config import session_scope, get_dbapi_connection

            params: List[Any] = [sym]
            # '1900-01-01' is the only no-data sentinel this store ever
            # writes (see mark_earnings_fetched below) -- filtered out here
            # so it never leaks into a real earnings-date/surprise read.
            clauses = " AND event_date != '1900-01-01'"
            if on_or_before:
                clauses += " AND event_date <= ?"
                params.append(str(on_or_before))
            if after:
                clauses += " AND event_date > ?"
                params.append(str(after))
            if actuals_only:
                clauses += " AND eps_actual IS NOT NULL"

            order = " ORDER BY event_date ASC" if after else " ORDER BY event_date DESC"
            if after and prefer_latest_fetch:
                order = (
                    " ORDER BY (fetched_at = (SELECT MAX(e2.fetched_at) FROM "
                    "earnings_events e2 WHERE e2.symbol = ?)) DESC, event_date ASC"
                )
                params.append(sym)
            limit_clause = ""
            if limit is not None:
                limit_clause = " LIMIT ?"
                params.append(int(limit))

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    db_rows = conn.execute(
                        "SELECT symbol, event_date, eps_actual, eps_estimated, "
                        "revenue_actual, revenue_estimated, last_updated, source, fetched_at "
                        f"FROM earnings_events WHERE symbol = ?{clauses}{order}{limit_clause}",  # nosec B608
                        tuple(params),
                    ).fetchall()

            return [
                {
                    "symbol": r[0],
                    "event_date": r[1],
                    "eps_actual": r[2],
                    "eps_estimated": r[3],
                    "revenue_actual": r[4],
                    "revenue_estimated": r[5],
                    "last_updated": r[6],
                    "source": r[7],
                    "fetched_at": r[8],
                }
                for r in db_rows
            ]
        except Exception as exc:
            logger.warning("HistoricalStore.get_earnings_events(%s) failed: %s", sym, exc)
            return []

    def latest_earnings_fetched_at(self, symbol: str) -> Optional[str]:
        """Most recent ``fetched_at`` across *symbol*'s earnings rows.

        Wall-clock, NOT an event date — this is the ``FMP_EARNINGS_REFRESH_HOURS``
        cadence input. ``None`` when nothing is stored OR on any read failure.
        """
        return self._latest_scalar(
            "SELECT MAX(fetched_at) FROM earnings_events WHERE symbol = ?",
            (symbol or "").strip().upper(),
            label="latest_earnings_fetched_at",
        )

    def next_earnings_by_symbol(
        self, symbols: Iterable[str], on_or_after: str, *, prefer_latest_fetch: bool = False
    ) -> Dict[str, Dict[str, Optional[str]]]:
        """Next scheduled earnings date and last fetch time per symbol (strict).

        For every requested symbol that has ANY ``earnings_events`` row
        (including the ``1900-01-01`` "fetched, no data" sentinel) returns
        ``{"next_date": <min event_date >= on_or_after, sentinel excluded, or
        None>, "fetched_at": <max fetched_at>}``. A symbol with no rows at all
        is ABSENT from the result: "never checked" is a different fact from
        "checked, none listed", and the paper earnings blackout treats the two
        differently.

        ``on_or_after`` is inclusive (an ISO date), so a report due today is
        visible -- unlike the ``Days_To_Earnings`` column, which uses
        ``event_date > as_of``. A scheduled date is public, so this is not
        lookahead.

        ``prefer_latest_fetch`` takes ``next_date`` from the rows the symbol's
        most recent fetch wrote, so a date the company has since moved (an
        older row the vendor no longer lists) is not read as still scheduled.
        When that fetch listed no such date (for example only the sentinel)
        the stored date is kept, as with the flag off: an empty vendor answer
        must not drop a real date from the gate. Off by default, so existing
        callers read exactly as before.

        Unlike :meth:`get_earnings_events`, a DB error RAISES instead of
        reading as "no rows": the caller fails closed on it. Symbols are
        upper-cased; the read runs in chunks of 500 to stay under SQLite's
        bound-parameter limit (one statement per chunk).
        """
        syms = sorted({str(s or "").strip().upper() for s in symbols} - {""})
        if not syms:
            return {}
        from db_config import session_scope, get_dbapi_connection

        out: Dict[str, Dict[str, Optional[str]]] = {}
        with self._lock:
            with session_scope(self.Session) as session:
                raw_conn = session.connection().connection
                conn = get_dbapi_connection(raw_conn)
                for i in range(0, len(syms), 500):
                    chunk = syms[i:i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    db_rows = conn.execute(
                        "SELECT symbol, "
                        "MIN(CASE WHEN event_date != '1900-01-01' AND event_date >= ? "
                        "THEN event_date END), MAX(fetched_at), "
                        "MIN(CASE WHEN event_date != '1900-01-01' AND event_date >= ? "
                        "AND fetched_at = (SELECT MAX(e2.fetched_at) FROM earnings_events e2 "
                        "WHERE e2.symbol = earnings_events.symbol) THEN event_date END) "
                        f"FROM earnings_events WHERE symbol IN ({placeholders}) "  # nosec B608
                        "GROUP BY symbol",
                        (str(on_or_after), str(on_or_after), *chunk),
                    ).fetchall()
                    for sym, next_date, fetched_at, latest_next in db_rows:
                        if prefer_latest_fetch and latest_next is not None:
                            next_date = latest_next
                        out[str(sym).upper()] = {
                            "next_date": str(next_date) if next_date is not None else None,
                            "fetched_at": str(fetched_at) if fetched_at is not None else None,
                        }
        return out

    def latest_fetch_earnings_dates(
        self, symbol: str, on_or_after: str
    ) -> Optional[Dict[str, Any]]:
        """Event dates from *symbol*'s most recent earnings fetch (strict).

        ``{"fetched_at": <MAX(fetched_at)>, "dates": [event_date >= on_or_after,
        ascending]}``, reading only the rows that latest fetch wrote (every row
        of one ``upsert_earnings_events`` call shares its ``fetched_at``), so a
        date FMP has since moved -- an older row it no longer lists -- is not
        read as still scheduled. The ``1900-01-01`` "fetched, none listed"
        sentinel counts as a fetch with no dates. ``None`` when the symbol has
        no rows at all ("never checked").

        Used by ``signals/news_catalyst.py::fetch_next_earnings_any`` (FMP PR 3)
        so the news catalyst reads the earnings calendar the pipeline's
        earnings feed already stores instead of downloading it again. A DB
        error RAISES (the caller falls back to the network).
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            return None
        from db_config import session_scope, get_dbapi_connection

        with self._lock:
            with session_scope(self.Session) as session:
                raw_conn = session.connection().connection
                conn = get_dbapi_connection(raw_conn)
                row = conn.execute(
                    "SELECT MAX(fetched_at) FROM earnings_events WHERE symbol = ?",
                    (sym,),
                ).fetchone()
                fetched_at = row[0] if row else None
                if fetched_at is None:
                    return None
                dates = conn.execute(
                    "SELECT event_date FROM earnings_events "
                    "WHERE symbol = ? AND fetched_at = ? AND event_date != '1900-01-01' "
                    "AND event_date >= ? ORDER BY event_date ASC",
                    (sym, fetched_at, str(on_or_after)),
                ).fetchall()
        return {"fetched_at": str(fetched_at), "dates": [str(d[0]) for d in dates]}

    def mark_earnings_fetched(self, symbol: str) -> None:
        """Record that *symbol* was fetched but FMP returned no earnings data.

        Inserts a sentinel row with ``event_date='1900-01-01'`` so
        ``latest_earnings_fetched_at`` returns a fresh timestamp and the
        cadence gate skips this symbol for ``FMP_EARNINGS_REFRESH_HOURS``.
        The sentinel date is filtered out of all query methods.
        """
        try:
            now_ts = self._now_utc_iso()
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        """INSERT OR REPLACE INTO earnings_events
                            (symbol, event_date, fetched_at, source)
                        VALUES (?, '1900-01-01', ?, 'fmp-no-data')""",
                        ((symbol or "").strip().upper(), now_ts),
                    )
        except Exception as exc:
            logger.warning("HistoricalStore.mark_earnings_fetched(%s) failed: %s", symbol, exc)

    def upsert_insider_stats(self, rows: List[Dict[str, Any]]) -> int:
        """Persist a batch of quarterly insider-transaction aggregates.

        Keys per dict: ``symbol``, ``year``, ``quarter``, plus any of
        ``acquired_transactions``, ``disposed_transactions``,
        ``acquired_disposed_ratio``, ``total_acquired``, ``total_disposed``,
        ``total_purchases``, ``total_sales``, ``cik``, ``source``. A row
        without a resolvable ``(symbol, year, quarter)`` is skipped, not
        defaulted.

        ``acquired_disposed_ratio`` is stored NULL whenever
        ``disposed_transactions`` is not > 0: the vendor's ``0.0`` there means
        "undefined", not "no buying" (CONSTRAINT #4).

        ``INSERT OR REPLACE`` is the right semantic for the CURRENT row
        specifically BECAUSE a quarter's aggregate keeps changing as late
        Form 4s land. But a replace leaves no trace, so every row that is new
        or differs from the stored one also appends a row to the append-only
        ``insider_stats_versions`` table (our UTC ``observed_at``), in the
        same transaction. Consumers still apply the minimum-lag filter (see
        the DDL comment) rather than reading the most recent quarter.

        Returns rows written, or 0 on ANY failure (CONSTRAINT #6).
        """
        if not rows:
            return 0
        try:
            from datetime import date as _date

            now_ts = self._now_utc_iso()
            today = _date.today()
            junk_skipped = 0
            prepared: List[Dict[str, Any]] = []
            for row in rows:
                sym = str(row.get("symbol") or "").strip().upper()
                year = _int_or_none(row.get("year"))
                quarter = _int_or_none(row.get("quarter"))
                if not sym or year is None or quarter is None:
                    continue
                if _insider_junk_reason(year, quarter, today) is not None:
                    junk_skipped += 1
                    continue
                disposed_tx = _int_or_none(row.get("disposed_transactions"))
                cik = str(row.get("cik") or "").strip() or None
                prepared.append({
                    "symbol": sym,
                    "year": year,
                    "quarter": quarter,
                    "acquired_transactions": _int_or_none(row.get("acquired_transactions")),
                    "disposed_transactions": disposed_tx,
                    "acquired_disposed_ratio": _insider_ratio_or_none(
                        self._nan_to_null(row.get("acquired_disposed_ratio")), disposed_tx,
                    ),
                    "total_acquired": self._nan_to_null(row.get("total_acquired")),
                    "total_disposed": self._nan_to_null(row.get("total_disposed")),
                    "total_purchases": _int_or_none(row.get("total_purchases")),
                    "total_sales": _int_or_none(row.get("total_sales")),
                    "source": str(row["source"]) if row.get("source") else None,
                    "cik": cik,
                })
            if junk_skipped:
                logger.debug(
                    "HistoricalStore: skipped %d junk insider_stats row(s) "
                    "(year < 1990, quarter outside 1-4, or a quarter starting "
                    "after today); never stored.", junk_skipped,
                )
            if not prepared:
                return 0

            from db_config import session_scope, get_dbapi_connection
            value_cols = ", ".join(_INSIDER_VALUE_COLS)
            n_vals = len(_INSIDER_VALUE_COLS)
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    if not getattr(conn, "in_transaction", False):
                        # Take the write lock before the first SELECT so the
                        # compare-then-write below cannot interleave with
                        # another writer.
                        conn.execute("BEGIN IMMEDIATE")
                    for new in prepared:
                        key = (new["symbol"], new["year"], new["quarter"])
                        old = conn.execute(
                            f"SELECT {value_cols}, cik, source, fetched_at "  # nosec B608
                            "FROM insider_stats WHERE symbol = ? AND year = ? AND quarter = ?",
                            key,
                        ).fetchone()
                        has_real_old = (
                            old is not None and old[n_vals + 1] != _INSIDER_SENTINEL_SOURCE
                        )
                        kind = self._insider_change_kind(new, old, has_real_old)
                        if kind is not None:
                            if kind == "restated":
                                self._insider_log_baseline(conn, key, old, now_ts)
                            self._insider_insert_version(conn, new, kind, now_ts)
                        old_cik = old[n_vals] if has_real_old else None
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO insider_stats
                                (symbol, year, quarter, acquired_transactions,
                                 disposed_transactions, acquired_disposed_ratio,
                                 total_acquired, total_disposed, total_purchases,
                                 total_sales, source, fetched_at, cik)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                new["symbol"], new["year"], new["quarter"],
                                new["acquired_transactions"], new["disposed_transactions"],
                                new["acquired_disposed_ratio"], new["total_acquired"],
                                new["total_disposed"], new["total_purchases"],
                                new["total_sales"], new["source"], now_ts,
                                new["cik"] or old_cik,
                            ),
                        )
            logger.debug("HistoricalStore: upserted %d insider_stats rows.", len(prepared))
            return len(prepared)
        except Exception as exc:
            logger.warning("HistoricalStore.upsert_insider_stats failed: %s", exc)
            self._safe_rollback()
            return 0

    @staticmethod
    def _insider_same(a: Any, b: Any) -> bool:
        if a is None or b is None:
            return a is None and b is None
        try:
            fa, fb = float(a), float(b)
        except (TypeError, ValueError):
            return a == b
        return abs(fa - fb) <= 1e-9 * max(1.0, abs(fa), abs(fb))

    def _insider_change_kind(
        self, new: Dict[str, Any], old: Optional[tuple], has_real_old: bool,
    ) -> Optional[str]:
        """``'new'`` / ``'restated'`` / ``None`` (unchanged) for one fetched row.

        The ratio is DERIVED from the transaction counts, so it is not compared:
        rows stored before the ratio fixes carry a vendor 0.0 or a share-based
        ratio that would otherwise read as a false restatement against the
        transaction-count ratio. A restated ratio always shows in the counts.
        ``cik`` filling in from NULL is not a restatement either.
        """
        if not has_real_old or old is None:
            return "new"
        n = len(_INSIDER_VALUE_COLS)
        old_vals = dict(zip(_INSIDER_VALUE_COLS, old[:n]))
        for col in _INSIDER_VALUE_COLS:
            if col == "acquired_disposed_ratio":
                continue
            if not self._insider_same(new[col], old_vals[col]):
                return "restated"
        old_cik = old[n]
        if old_cik is not None and new["cik"] is not None and old_cik != new["cik"]:
            return "restated"
        return None

    @staticmethod
    def _insider_insert_version(
        conn: Any, new: Dict[str, Any], kind: str, observed_at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO insider_stats_versions
                (symbol, year, quarter, change_kind, acquired_transactions,
                 disposed_transactions, acquired_disposed_ratio, total_acquired,
                 total_disposed, total_purchases, total_sales, cik, source,
                 observed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new["symbol"], new["year"], new["quarter"], kind,
                new["acquired_transactions"], new["disposed_transactions"],
                new["acquired_disposed_ratio"], new["total_acquired"],
                new["total_disposed"], new["total_purchases"], new["total_sales"],
                new["cik"], new["source"], observed_at,
            ),
        )

    @staticmethod
    def _insider_log_baseline(
        conn: Any, key: tuple, old: tuple, observed_at: str,
    ) -> None:
        """Capture a stored row that predates the version table, once, so the
        first restatement of it keeps the value it replaced."""
        exists = conn.execute(
            "SELECT 1 FROM insider_stats_versions "
            "WHERE symbol = ? AND year = ? AND quarter = ? LIMIT 1",
            key,
        ).fetchone()
        if exists:
            return
        n = len(_INSIDER_VALUE_COLS)
        vals = dict(zip(_INSIDER_VALUE_COLS, old[:n]))
        vals["acquired_disposed_ratio"] = _insider_ratio_or_none(
            vals["acquired_disposed_ratio"], vals["disposed_transactions"],
        )
        base = {"symbol": key[0], "year": key[1], "quarter": key[2],
                "cik": old[n], "source": old[n + 1], **vals}
        HistoricalStore._insider_insert_version(
            conn, base, "baseline", str(old[n + 2] or observed_at),
        )

    def get_insider_stats(
        self,
        symbol: str,
        *,
        limit: Optional[int] = None,
        real_only: bool = True,
        min_lag_days: Optional[int] = None,
        as_of: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Return *symbol*'s stored quarterly insider aggregates, newest first.

        ``real_only`` (default True) returns real vendor rows only:
        ``source = 'fmp'``, quarter 1-4, year >= 1990, and a quarter that has
        not ended after ``as_of`` (default today). That excludes the year-0
        ``fmp-no-data`` cadence sentinels, year-0/year-24 vendor junk and
        future-dated rows, so ``limit=1`` is the newest REAL quarter, never a
        junk row that sorts first. ``real_only=False`` is the raw archive read
        (everything stored, for audits).

        Semantics of "future": the READ returns COMPLETED quarters only (a
        quarter still in progress, still accruing Form 4s, is withheld, as the
        minimum-lag rule would withhold it anyway), while the junk rule used by
        ``upsert_insider_stats`` and ``prune_insider_junk`` only rejects quarters
        that START after today. An in-progress quarter is stored and kept, just
        not returned until it ends.

        ``min_lag_days`` (default None = no lag) additionally drops quarters
        that ended fewer than that many days before ``as_of``. It is optional
        because the lag is a consumer-side judgment call
        (``settings.FMP_INSIDER_MIN_LAG_DAYS``, see the DDL comment); callers
        that feed a score or a flag should pass it. ``limit`` applies AFTER
        every filter, so ``limit=1, min_lag_days=45`` is the latest usable
        quarter.

        ``acquired_disposed_ratio`` reads back NULL whenever
        ``disposed_transactions`` is not > 0 (rows stored before the vendor-0.0
        fix included).

        ``[]`` on an empty table OR any read failure (CONSTRAINT #6).
        """
        sym = (symbol or "").strip().upper()
        if not sym:
            return []
        try:
            from datetime import date as _date

            from db_config import session_scope, get_dbapi_connection

            today = as_of if as_of is not None else _date.today()
            where = "symbol = ?"
            params: List[Any] = [sym]
            if real_only:
                where += (
                    " AND source = 'fmp' AND quarter BETWEEN 1 AND 4 AND year >= ?"
                )
                params.append(_INSIDER_MIN_PLAUSIBLE_YEAR)

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    db_rows = conn.execute(
                        "SELECT symbol, year, quarter, acquired_transactions, "
                        "disposed_transactions, acquired_disposed_ratio, total_acquired, "
                        "total_disposed, total_purchases, total_sales, source, fetched_at, "
                        f"cik FROM insider_stats WHERE {where} "  # nosec B608
                        "ORDER BY year DESC, quarter DESC",
                        tuple(params),
                    ).fetchall()

            out: List[Dict[str, Any]] = []
            for r in db_rows:
                if real_only or min_lag_days is not None:
                    q_end = _insider_quarter_end(r[1], r[2])
                    if q_end is None:
                        continue
                    if real_only and q_end > today:
                        continue
                    if min_lag_days is not None and (today - q_end).days < int(min_lag_days):
                        continue
                out.append({
                    "symbol": r[0],
                    "year": r[1],
                    "quarter": r[2],
                    "acquired_transactions": r[3],
                    "disposed_transactions": r[4],
                    "acquired_disposed_ratio": _insider_ratio_or_none(r[5], r[4]),
                    "total_acquired": r[6],
                    "total_disposed": r[7],
                    "total_purchases": r[8],
                    "total_sales": r[9],
                    "source": r[10],
                    "fetched_at": r[11],
                    "cik": r[12],
                })
                if limit is not None and len(out) >= int(limit):
                    break
            return out
        except Exception as exc:
            logger.warning("HistoricalStore.get_insider_stats(%s) failed: %s", sym, exc)
            return []

    def prune_insider_junk(
        self, *, dry_run: bool = True, as_of: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """One-time cleanup of vendor junk in ``insider_stats``.

        Junk = a non-sentinel row whose year is < 1990 (year 0, year 24), whose
        quarter is not 1-4, or whose quarter STARTS after ``as_of`` (dated
        2027-2031 by a mistyped transaction date). A quarter that has started
        but not ended is real and is kept (the default READ withholds it until
        it has ended, see ``get_insider_stats``). The reader already excludes
        the junk; this only tidies the table. ``upsert_insider_stats`` no longer
        stores such rows, so the cleanup stays done.

        NEVER touches the ``(symbol, 0, 0, 'fmp-no-data')`` sentinels: those are
        how ``mark_insider_fetched`` tells the cadence gate "fetched, FMP has
        nothing". If a deleted junk row held a symbol's freshest ``fetched_at``
        the symbol's sentinel is re-stamped with it, so pruning never makes a
        symbol look due early. Also NULLs the stored ratio where
        ``disposed_transactions = 0`` (the vendor's undefined 0.0). The version
        table is never modified. Idempotent: a second run finds nothing.

        ``dry_run=True`` (the default) changes nothing and returns the report.
        Never raises: a failure returns ``{"error": ...}``.
        """
        try:
            from datetime import date as _date

            from db_config import session_scope, get_dbapi_connection

            today = as_of if as_of is not None else _date.today()
            report: Dict[str, Any] = {
                "dry_run": bool(dry_run), "scanned": 0, "junk_rows": 0,
                "by_reason": {}, "symbols_affected": 0,
                "sentinels_kept": 0, "cadence_restamped": 0,
                "undefined_ratio_rows_nulled": 0, "examples": [],
            }
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    all_rows = conn.execute(
                        "SELECT symbol, year, quarter, source, fetched_at, "
                        "acquired_disposed_ratio, disposed_transactions "
                        "FROM insider_stats"
                    ).fetchall()
                    report["scanned"] = len(all_rows)

                    junk: List[tuple] = []
                    kept_max: Dict[str, str] = {}
                    undefined: List[tuple] = []
                    for sym, year, quarter, source, fetched_at, ratio, disp_tx in all_rows:
                        if year == 0 and quarter == 0 and source == _INSIDER_SENTINEL_SOURCE:
                            report["sentinels_kept"] += 1
                            kept_max[sym] = max(kept_max.get(sym, ""), fetched_at or "")
                            continue
                        reason = _insider_junk_reason(year, quarter, today)
                        if reason:
                            junk.append((sym, year, quarter, reason, fetched_at))
                            continue
                        kept_max[sym] = max(kept_max.get(sym, ""), fetched_at or "")
                        if ratio is not None and disp_tx == 0:
                            undefined.append((sym, year, quarter))

                    deleted_max: Dict[str, str] = {}
                    for sym, year, quarter, reason, fetched_at in junk:
                        report["by_reason"][reason] = report["by_reason"].get(reason, 0) + 1
                        deleted_max[sym] = max(deleted_max.get(sym, ""), fetched_at or "")
                        if len(report["examples"]) < 10:
                            report["examples"].append(
                                {"symbol": sym, "year": year, "quarter": quarter, "reason": reason}
                            )
                    restamp = {
                        sym: ts for sym, ts in deleted_max.items()
                        if ts and ts > kept_max.get(sym, "")
                    }
                    report["junk_rows"] = len(junk)
                    report["symbols_affected"] = len(deleted_max)
                    report["cadence_restamped"] = len(restamp)
                    report["undefined_ratio_rows_nulled"] = len(undefined)

                    if not dry_run:
                        conn.executemany(
                            "DELETE FROM insider_stats WHERE symbol = ? AND year = ? AND quarter = ?",
                            [(j[0], j[1], j[2]) for j in junk],
                        )
                        conn.executemany(
                            "INSERT OR REPLACE INTO insider_stats "
                            "(symbol, year, quarter, fetched_at, source) "
                            "VALUES (?, 0, 0, ?, ?)",
                            [(sym, ts, _INSIDER_SENTINEL_SOURCE) for sym, ts in restamp.items()],
                        )
                        conn.executemany(
                            "UPDATE insider_stats SET acquired_disposed_ratio = NULL "
                            "WHERE symbol = ? AND year = ? AND quarter = ?",
                            undefined,
                        )
            return report
        except Exception as exc:
            logger.warning("HistoricalStore.prune_insider_junk failed: %s", exc)
            self._safe_rollback()
            return {"error": str(exc)}

    def latest_insider_fetched_at(self, symbol: str) -> Optional[str]:
        """Most recent ``fetched_at`` across *symbol*'s insider rows.

        Wall-clock cadence input for ``FMP_INSIDER_REFRESH_DAYS`` — distinct
        from the ``(year, quarter)`` period, which is the causality anchor.
        ``None`` when nothing is stored OR on any read failure.
        """
        return self._latest_scalar(
            "SELECT MAX(fetched_at) FROM insider_stats WHERE symbol = ?",
            (symbol or "").strip().upper(),
            label="latest_insider_fetched_at",
        )

    def mark_insider_fetched(self, symbol: str) -> None:
        """Record that *symbol* was fetched but FMP returned no insider data.

        Inserts a sentinel row with ``year=0, quarter=0`` so
        ``latest_insider_fetched_at`` returns a fresh timestamp and the
        cadence gate skips this symbol for ``FMP_INSIDER_REFRESH_DAYS``.
        The sentinel ``(symbol, 0, 0)`` PK never collides with real
        year/quarter combos, and the minimum-lag filter in production_steps
        will naturally skip it (quarter_end has no entry for quarter=0).
        """
        try:
            now_ts = self._now_utc_iso()
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        """INSERT OR REPLACE INTO insider_stats
                            (symbol, year, quarter, fetched_at, source)
                        VALUES (?, 0, 0, ?, 'fmp-no-data')""",
                        ((symbol or "").strip().upper(), now_ts),
                    )
        except Exception as exc:
            logger.warning("HistoricalStore.mark_insider_fetched(%s) failed: %s", symbol, exc)

    def upsert_sector_snapshots(self, rows: List[Dict[str, Any]]) -> int:
        """Persist a batch of dated per-sector PE / 1-day-change snapshots.

        Keys per dict: ``sector``, ``date``, and any of ``pe``, ``change_pct``,
        ``source``. A row without both ``sector`` and ``date`` is skipped.

        ``date`` MUST be the source's own snapshot date, not the fetch time —
        both FMP endpoints behind this are date-parameterized, which is the
        only reason this feed has a real point-in-time story at all. Passing
        today's date for a backfilled snapshot would throw that away silently.

        Returns rows written, or 0 on ANY failure (CONSTRAINT #6).
        """
        if not rows:
            return 0
        try:
            now_ts = self._now_utc_iso()
            prepared: List[tuple] = []
            for row in rows:
                sector = str(row.get("sector") or "").strip()
                date_str = str(row.get("date") or "").strip()
                if not sector or not date_str:
                    continue
                prepared.append(
                    (
                        sector,
                        date_str,
                        self._nan_to_null(row.get("pe")),
                        self._nan_to_null(row.get("change_pct")),
                        str(row["source"]) if row.get("source") else None,
                        now_ts,
                    )
                )
            if not prepared:
                return 0

            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO sector_snapshots
                            (sector, date, pe, change_pct, source, fetched_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        prepared,
                    )
            logger.debug("HistoricalStore: upserted %d sector_snapshots rows.", len(prepared))
            return len(prepared)
        except Exception as exc:
            logger.warning("HistoricalStore.upsert_sector_snapshots failed: %s", exc)
            self._safe_rollback()
            return 0

    def get_sector_snapshots(self, *, as_of: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        """Return the latest per-sector snapshot at or before *as_of*.

        Keyed by sector name. With ``as_of`` supplied, rows dated after the
        cutoff are excluded — genuinely point-in-time here, unlike the other
        three FMP feeds (see the DDL comment). Each sector independently
        resolves to ITS OWN most recent qualifying date, so a sector missing
        from the cutoff date's snapshot falls back to its last known one rather
        than disappearing.

        ``{}`` on an empty table OR any read failure (CONSTRAINT #6). ``pe`` /
        ``change_pct`` are ``None`` when unreported, never 0.0.
        """
        try:
            from db_config import session_scope, get_dbapi_connection

            params: List[Any] = []
            date_clause = ""
            if as_of:
                date_clause = " WHERE date <= ?"
                params.append(str(as_of))

            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    db_rows = conn.execute(
                        "SELECT s.sector, s.date, s.pe, s.change_pct, s.source, s.fetched_at "
                        "FROM sector_snapshots s "
                        "JOIN (SELECT sector, MAX(date) AS max_date FROM sector_snapshots"
                        f"{date_clause} GROUP BY sector) m "
                        "ON s.sector = m.sector AND s.date = m.max_date",  # nosec B608
                        tuple(params),
                    ).fetchall()

            return {
                str(r[0]): {
                    "sector": r[0],
                    "date": r[1],
                    "pe": r[2],
                    "change_pct": r[3],
                    "source": r[4],
                    "fetched_at": r[5],
                }
                for r in db_rows
            }
        except Exception as exc:
            logger.warning("HistoricalStore.get_sector_snapshots failed: %s", exc)
            return {}

    def latest_sector_snapshot_date(self) -> Optional[str]:
        """Most recent stored sector-snapshot ``date`` across all sectors.

        The cadence input for the sector feed (2 requests per cycle total, so
        it is gated per-cycle rather than per-symbol). ``None`` when nothing is
        stored OR on any read failure (CONSTRAINT #6).
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    row = conn.execute("SELECT MAX(date) FROM sector_snapshots").fetchone()
            if not row or row[0] is None:
                return None
            return str(row[0])
        except Exception as exc:
            logger.warning("HistoricalStore.latest_sector_snapshot_date failed: %s", exc)
            return None

    def _latest_scalar(self, sql: str, key: str, *, label: str) -> Optional[str]:
        """Shared MAX(...) helper for the per-symbol FMP cadence accessors.

        ``None`` on an empty key, an empty result, OR any read failure — the
        cadence caller treats all three identically ("no idea how current this
        is, go fetch"), so collapsing them here loses nothing.
        """
        if not key:
            return None
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    row = conn.execute(sql, (key,)).fetchone()
            if not row or row[0] is None:
                return None
            return str(row[0])
        except Exception as exc:
            logger.warning("HistoricalStore.%s(%s) failed: %s", label, key, exc)
            return None

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — sentiment_ingestion_audit (Sentiment Pipeline Phase 2)
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def sentiment_doc_key(
        symbol: str,
        source_name: str,
        as_of_iso: str,
        text_content: str,
        author_handle: Optional[str] = None,
    ) -> str:
        """Cross-cycle identity of one archived sentiment document:
        sha256 of ``source|SYMBOL|as_of(ISO)|author|text`` (author ``""`` when
        absent, so two accounts posting the same text at the same moment stay
        two documents). ``as_of_iso`` is the exact string stored in the
        ``as_of`` column (``pd.Timestamp(as_of).isoformat()``), so
        scripts/dedupe_sentiment_audit.py can recompute it from stored rows."""
        author = "" if author_handle is None else str(author_handle)
        raw = f"{source_name}|{str(symbol).upper()}|{as_of_iso}|{author}|{text_content}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def resolve_trading_day(as_of_utc: datetime) -> str:
        """Resolve a document timestamp to its trading-day label (YYYY-MM-DD).

        Leakage-critical rule: any timestamp at/after the 16:00 America/New_York
        market close rolls to the NEXT trading day -- a document published after
        today's close cannot be attributed to today's close-to-close signal.
        Weekend timestamps (and the weekend a post-close Friday roll lands on)
        also roll forward to the following Monday. No holiday calendar is
        applied (same documented limitation as
        ``shared.market_hours.is_us_market_open`` -- would require
        ``pandas_market_calendars``, not a project dependency).

        Parameters
        ----------
        as_of_utc : datetime
            The document's raw publish/post timestamp. Naive datetimes are
            assumed UTC.
        """
        if as_of_utc.tzinfo is None:
            as_of_utc = as_of_utc.replace(tzinfo=timezone.utc)
        as_of_et = as_of_utc.astimezone(_SENTIMENT_ET)
        if as_of_et.hour >= _SENTIMENT_MARKET_CLOSE_HOUR:
            as_of_et = as_of_et + timedelta(days=1)
        while as_of_et.weekday() >= 5:  # Saturday=5, Sunday=6 -> roll to Monday
            as_of_et = as_of_et + timedelta(days=1)
        return as_of_et.strftime("%Y-%m-%d")

    def save_sentiment_documents(self, documents: List[Dict[str, Any]]) -> bool:
        """Persist a batch of ingested sentiment documents, one row each.

        Each dict in ``documents`` must carry: ``as_of`` (datetime), ``symbol``,
        ``source_name``, ``text_content``, ``raw_sentiment_score``. Optional
        credibility keys (``author_handle``, ``s_authority``, ``s_humanity``,
        ``s_verification``, ``credibility_weight``, ``is_bot``) default to
        ``None``/``0`` for sources with no credibility signal (e.g. FMP
        headlines) -- never fabricated (CONSTRAINT #4). ``final_weighted_score``
        defaults to ``raw_sentiment_score`` when no ``credibility_weight`` is
        supplied. ``verification_method`` (``'placeholder'`` | ``'heuristic'``
        | ``'llm'`` -- see :class:`signals.credibility.CredibilityScore`)
        defaults to ``'placeholder'``, honestly recording that no real check
        ran unless the caller says otherwise. ``trading_day`` is derived here
        via ``resolve_trading_day()`` so callers never compute it ad-hoc.

        Dead-letter resilient (CONSTRAINT #6): any failure is logged and
        swallowed so an ingestion-side write can never block the live pipeline.
        Returns ``True`` when the batch was written (or was empty), ``False``
        on a swallowed failure -- ``CompositeSentimentSource`` advances a
        source's fetch coverage only on ``True``.
        """
        if not documents:
            return True
        try:
            now_ts = self._now_utc_iso()
            rows = []
            for doc in documents:
                as_of = doc["as_of"]
                credibility_weight = doc.get("credibility_weight")
                raw_score = float(doc["raw_sentiment_score"])
                final_score = (
                    float(doc["final_weighted_score"])
                    if doc.get("final_weighted_score") is not None
                    else raw_score
                )
                as_of_iso = pd.Timestamp(as_of).isoformat()
                symbol_u = str(doc["symbol"]).upper()
                source_name = str(doc["source_name"])
                text_content = str(doc["text_content"])
                rows.append((
                    as_of_iso,
                    self.resolve_trading_day(as_of),
                    symbol_u,
                    source_name,
                    doc.get("author_handle"),
                    text_content,
                    raw_score,
                    doc.get("s_authority"),
                    doc.get("s_humanity"),
                    doc.get("s_verification"),
                    credibility_weight,
                    int(doc.get("is_bot") or 0),
                    final_score,
                    now_ts,
                    str(doc.get("verification_method") or "placeholder"),
                    self.sentiment_doc_key(
                        symbol_u, source_name, as_of_iso, text_content, doc.get("author_handle")
                    ),
                ))
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    before = conn.total_changes
                    # OR IGNORE on the UNIQUE doc_key index: a document an
                    # earlier cycle already archived is a no-op, not a copy.
                    conn.executemany(
                        f"""
                        INSERT OR IGNORE INTO sentiment_ingestion_audit
                            ({_SENTIMENT_AUDIT_INSERT_COLS})
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,  # nosec B608
                        rows,
                    )
                    inserted = conn.total_changes - before
            logger.debug(
                "HistoricalStore: inserted %d new sentiment_ingestion_audit rows "
                "(%d already archived).",
                inserted, len(rows) - inserted,
            )
            return True
        except Exception as exc:
            logger.warning("HistoricalStore.save_sentiment_documents failed: %s", exc)
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — sentiment_llm_verification_cache (Sentiment Pipeline
    # Phase 2 PR2, AI-Assisted Credibility Filtering)
    # ─────────────────────────────────────────────────────────────────────────

    def get_cached_verification(self, doc_hash: str) -> Optional[Tuple[bool, float]]:
        """Return ``(verifiable, confidence)`` for a previously-verified
        document, or ``None`` on a cache miss OR any read failure.

        Dead-letter resilient (CONSTRAINT #6): a DB read failure degrades to
        ``None`` (treated by the caller identically to "not cached yet"),
        never raises. ``doc_hash`` is
        ``signals.credibility._doc_content_hash(doc)`` -- a sha256 of
        ``source_name|symbol|text_content``, stable across a trading-day
        roll (deliberately not keyed on ``trading_day``).
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    row = conn.execute(
                        "SELECT verifiable, confidence FROM sentiment_llm_verification_cache "
                        "WHERE doc_hash = ?",
                        (doc_hash,),
                    ).fetchone()
            if row is None:
                return None
            return bool(row[0]), float(row[1])
        except Exception as exc:
            logger.warning("HistoricalStore.get_cached_verification failed: %s", exc)
            return None

    def save_verification(self, doc_hash: str, verifiable: bool, confidence: float) -> None:
        """Persist an LLM verification verdict for ``doc_hash``.

        Idempotent overwrite (``INSERT OR REPLACE``) — a repeat verification
        of the same content hash (e.g. a race between two ingestion cycles)
        simply refreshes ``cached_at`` rather than raising a PK conflict.
        Dead-letter resilient (CONSTRAINT #6): any write failure is logged
        and swallowed so a cache-write failure can never block ingestion.
        """
        try:
            now_ts = self._now_utc_iso()
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO sentiment_llm_verification_cache "
                        "(doc_hash, verifiable, confidence, cached_at) VALUES (?, ?, ?, ?)",
                        (doc_hash, int(bool(verifiable)), float(confidence), now_ts),
                    )
        except Exception as exc:
            logger.warning("HistoricalStore.save_verification failed: %s", exc)

    def get_sentiment_aggregate_by_symbol(self, trading_day: str) -> Dict[str, Dict[str, float]]:
        """Aggregate ``sentiment_ingestion_audit`` rows for one trading day,
        one dict per symbol -- read-only, vectorized pandas aggregation (no
        per-row Python loop), consumed by
        ``signals.news_catalyst.NewsCatalystSignal.pre_compute()``.

        Returns ``{}`` on any failure or when no rows exist for the day
        (CONSTRAINT #6 -- never raises). Each per-symbol dict has keys
        ``credibility_weighted_sentiment`` (a genuine credibility-WEIGHTED
        mean -- ``sum(final_weighted_score) / sum(credibility_weight)``, NOT
        a plain per-document mean; see the Finding 5 note below),
        ``bot_activity_ratio`` (mean ``is_bot``), and
        ``aggregated_source_credibility`` (mean ``credibility_weight``,
        ``NaN``-safe when every row for that symbol has a ``NULL`` weight).

        Strictly scoped to ``trading_day`` -- this is the leakage-critical
        read side of ``resolve_trading_day()``'s write-side roll: a document
        whose ``as_of`` rolled to ``t+1`` at write time is simply absent from
        a query for trading day ``t``, so it can never influence day ``t``'s
        aggregate.

        Finding 5 fix (document-count-flooding gameability)
        -----------------------------------------------------
        ``final_weighted_score`` is already ``raw_sentiment_score *
        credibility_weight`` per document (see
        ``data/sentiment_sources.py::CompositeSentimentSource._archive``).
        A plain ``.mean()`` over that column divides by document COUNT, not
        by total credibility WEIGHT -- so a flood of many low-credibility
        documents (``credibility_weight`` floored at 0.1, never zero; see
        ``signals/credibility.py``) dilutes the aggregate toward the flood's
        own direction in proportion to how many of them there are, rather
        than how much credibility-weighted evidence they actually carry.
        Dividing by ``sum(credibility_weight)`` instead is the textbook
        weighted-mean correction: each document's influence on the aggregate
        is proportional to its own credibility weight, not to "one vote per
        document" -- a large volume of low-credibility documents now needs a
        correspondingly large total WEIGHT (not just a large COUNT) to move
        the aggregate as far as a handful of high-credibility documents can.
        Symbols with zero total credibility weight for the day (should not
        occur in practice given the 0.1 floor, but guarded defensively) fall
        back to ``NaN`` rather than a division-by-zero crash or a fabricated
        0.0 (CONSTRAINT #4).
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    cursor = conn.execute(
                        """
                        SELECT symbol, final_weighted_score, is_bot, credibility_weight
                        FROM sentiment_ingestion_audit
                        WHERE trading_day = ?
                        """,
                        (trading_day,),
                    )
                    rows = cursor.fetchall()
            if not rows:
                return {}
            df = pd.DataFrame(
                rows, columns=["symbol", "final_weighted_score", "is_bot", "credibility_weight"]
            )
            grouped = df.groupby("symbol").agg(
                bot_activity_ratio=("is_bot", "mean"),
                aggregated_source_credibility=("credibility_weight", "mean"),
            )
            # Numerator and denominator over the SAME rows: a document with a
            # NULL credibility_weight (or score) contributes to neither, else a
            # mixed day divides weighted+unweighted scores by the weighted rows'
            # weight alone and leaves [-1, 1].
            weighted = df.dropna(subset=["final_weighted_score", "credibility_weight"])
            weighted_sums = weighted.groupby("symbol").agg(
                summed_final_weighted_score=("final_weighted_score", "sum"),
                summed_credibility_weight=("credibility_weight", "sum"),
            )
            grouped = grouped.join(weighted_sums, how="left")
            result: Dict[str, Dict[str, float]] = {}

            # F-03 FIX: Replace iterrows() with itertuples() for a significant
            # speedup when processing many symbols, without the parallel
            # same-length .to_numpy() arrays' positional-indexing bookkeeping
            # (grouped's columns -- summed_final_weighted_score,
            # summed_credibility_weight, bot_activity_ratio,
            # aggregated_source_credibility -- are all valid Python
            # identifiers, so itertuples() carries none of the "Adj Close"
            # column-name risk _upsert_bars avoids it for elsewhere).
            for row in grouped.itertuples():
                weight_sum = row.summed_credibility_weight
                if not pd.isna(weight_sum) and weight_sum > 1e-12:
                    credibility_weighted_sentiment = float(
                        row.summed_final_weighted_score / weight_sum
                    )
                else:
                    credibility_weighted_sentiment = float("nan")

                agg_cred = row.aggregated_source_credibility

                result[str(row.Index)] = {
                    "credibility_weighted_sentiment": credibility_weighted_sentiment,
                    "bot_activity_ratio": float(row.bot_activity_ratio),
                    "aggregated_source_credibility": (
                        float(agg_cred) if not pd.isna(agg_cred) else float("nan")
                    ),
                }
            return result
        except Exception as exc:
            logger.warning("HistoricalStore.get_sentiment_aggregate_by_symbol failed: %s", exc)
            return {}

    def get_sentiment_daily_by_source_class(
        self, symbols: List[str], start_day: str, end_day: str
    ) -> Dict[str, Dict[str, Dict[str, float]]]:
        """Aggregate ``sentiment_ingestion_audit`` rows per ``(symbol,
        trading_day)``, split into NEWS vs. COMMENT buckets via
        ``data.sentiment_source_class.classify_source`` -- the shared read
        this feeds Sector Selection's Sector Heat Factor (news+review volume)
        and the composite sentiment index S_t (news_score/review_score).

        Returns ``{symbol: {trading_day: {news_count, news_mean_score,
        comment_count, comment_mean_score}}}``. Read-only, vectorized pandas
        groupby (no per-row Python loop). ``{}`` on any failure, on an empty
        ``symbols``/date range, or when no rows match (CONSTRAINT #6 --
        never raises).

        NaN vs. zero (CONSTRAINT #4): a ``(symbol, trading_day)`` with rows
        in one class but none in the other gets a genuine ``0`` count and
        ``NaN`` mean score for the empty class -- "we ingested that day and
        saw nothing from that class" is a real zero. A ``(symbol,
        trading_day)`` entirely absent from the returned dict was never
        observed at all -- callers MUST treat a missing key as unknown
        coverage, never coerce it to zero themselves, since ingestion being
        off entirely (``SENTIMENT_INGESTION_ENABLED=False``, today's
        default) looks identical to a real quiet day at this call's level;
        distinguishing "off" from "quiet" is ``get_sentiment_archive_depth_
        by_source``'s job, not this method's.
        """
        if not symbols or not start_day or not end_day:
            return {}
        try:
            from data.sentiment_source_class import classify_source
            from db_config import session_scope, get_dbapi_connection
            syms = sorted({str(s).upper() for s in symbols})
            rows: list = []
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    # Chunks of 500 symbols (one statement each) stay under
                    # SQLite's bound-variable limit; one unchunked IN (...)
                    # over a large universe raised, and the except below
                    # turned that into {} -- "no coverage" (same pattern as
                    # next_earnings_by_symbol).
                    for i in range(0, len(syms), 500):
                        chunk = syms[i:i + 500]
                        placeholders = ",".join("?" for _ in chunk)
                        cursor = conn.execute(
                            f"""
                            SELECT symbol, trading_day, source_name, final_weighted_score
                            FROM sentiment_ingestion_audit
                            WHERE trading_day >= ? AND trading_day <= ?
                              AND symbol IN ({placeholders})
                            """,  # nosec B608
                            [start_day, end_day, *chunk],
                        )
                        rows.extend(cursor.fetchall())
            if not rows:
                return {}
            df = pd.DataFrame(
                rows, columns=["symbol", "trading_day", "source_name", "final_weighted_score"]
            )
            df["source_class"] = df["source_name"].map(classify_source)
            df = df[df["source_class"].isin(("news", "comment"))]
            if df.empty:
                return {}
            grouped = df.groupby(["symbol", "trading_day", "source_class"]).agg(
                count=("final_weighted_score", "size"),
                mean_score=("final_weighted_score", "mean"),
            )
            result: Dict[str, Dict[str, Dict[str, float]]] = {}

            # F-03 FIX: Replace iterrows() with itertuples() for a significant
            # speedup when processing many symbols and days, without the
            # parallel same-length .to_numpy() arrays' positional-indexing
            # bookkeeping ("count"/"mean_score" are both valid Python
            # identifiers and don't collide with namedtuple's own count()/
            # index() methods -- itertuples() assigns them as real fields).
            for row in grouped.itertuples():
                sym, day, src_class = (str(v) for v in row.Index)

                by_day = result.setdefault(sym, {}).setdefault(
                    day,
                    {
                        "news_count": float("nan"),
                        "news_mean_score": float("nan"),
                        "comment_count": float("nan"),
                        "comment_mean_score": float("nan"),
                    },
                )
                by_day[f"{src_class}_count"] = float(row.count)

                m_score = row.mean_score
                by_day[f"{src_class}_mean_score"] = (
                    float(m_score) if pd.notna(m_score) else float("nan")
                )
            # A class with zero ingested rows for a day that WAS observed
            # (the other class has rows) is a genuine zero count, not an
            # unknown -- fill count only, leave the mean score NaN (there is
            # no score to average over zero rows).
            for by_symbol in result.values():
                for by_day in by_symbol.values():
                    if pd.isna(by_day["news_count"]) and not pd.isna(by_day["comment_count"]):
                        by_day["news_count"] = 0.0
                    if pd.isna(by_day["comment_count"]) and not pd.isna(by_day["news_count"]):
                        by_day["comment_count"] = 0.0
            return result
        except Exception as exc:
            logger.warning("HistoricalStore.get_sentiment_daily_by_source_class failed: %s", exc)
            return {}

    def get_sentiment_archive_depth_by_source(self) -> Dict[str, Dict[str, Any]]:
        """Per-source archive depth for ``sentiment_ingestion_audit`` --
        earliest/latest ``as_of``, row count, and derived ``depth_days``,
        grouped by ``source_name``.

        Lets a future validation gate check institutional-source depth
        (GDELT/EDGAR -- policy-trusted, genuinely backfillable, zero
        credibility bias) SEPARATELY from social-source depth (comment sources --
        backfillable only with degraded historical credibility, since a
        backfilled post's ``S_authority`` can only reflect the author's
        CURRENT account state; Yahoo RSS -- not backfillable at all, live-
        only) rather than one blended ``settings.SENTIMENT_PIT_MIN_MONTHS``
        number that could overstate confidence in the weaker component.

        Read-only, single grouped SQL aggregation (no per-row Python loop).
        Returns ``{}`` on any failure or when the table is empty
        (CONSTRAINT #6).
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    cursor = conn.execute(
                        """
                        SELECT source_name, MIN(as_of), MAX(as_of), COUNT(*)
                        FROM sentiment_ingestion_audit
                        GROUP BY source_name
                        """
                    )
                    rows = cursor.fetchall()
            if not rows:
                return {}
            now = datetime.now(timezone.utc)
            result: Dict[str, Dict[str, Any]] = {}
            for source_name, earliest_as_of, latest_as_of, count in rows:
                depth_days: Optional[int] = None
                try:
                    earliest = pd.Timestamp(earliest_as_of)
                    if earliest.tzinfo is None:
                        earliest = earliest.tz_localize("UTC")
                    depth_days = (now - earliest.to_pydatetime()).days
                except Exception:
                    depth_days = None
                result[str(source_name)] = {
                    "earliest_as_of": earliest_as_of,
                    "latest_as_of": latest_as_of,
                    "document_count": int(count),
                    "depth_days": depth_days,
                }
            return result
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_sentiment_archive_depth_by_source failed: %s", exc
            )
            return {}

    def get_sentiment_high_water_marks(self) -> Dict[Tuple[str, str], datetime]:
        """Newest archived ``as_of`` per ``(SYMBOL, source_name)`` in
        ``sentiment_ingestion_audit``, as tz-aware UTC datetimes.

        Used by ``CompositeSentimentSource.fetch_all()`` to ask each source
        only for documents newer than what is already archived. ``as_of`` is
        stored as ``pd.Timestamp(...).isoformat()`` text whose UTC offset can
        differ by source (and naive strings mean UTC, as in
        ``resolve_trading_day``), so a plain ``MAX(as_of)`` string compare
        could pick the wrong row; ``MAX(julianday(as_of))`` compares the
        instants in UTC. Rows SQLite cannot parse yield NULL and are skipped,
        as is any group whose maximum does not parse back.

        Read-only, one grouped query. Returns ``{}`` on any failure or an
        empty table (CONSTRAINT #6) -- the caller then uses its plain
        lookback window.
        """
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    rows = conn.execute(
                        """
                        SELECT symbol, source_name,
                               strftime('%Y-%m-%dT%H:%M:%S', MAX(julianday(as_of)))
                        FROM sentiment_ingestion_audit
                        GROUP BY symbol, source_name
                        """
                    ).fetchall()
            marks: Dict[Tuple[str, str], datetime] = {}
            for symbol, source_name, newest in rows:
                if not newest or symbol is None or source_name is None:
                    continue
                try:
                    parsed = datetime.strptime(str(newest), "%Y-%m-%dT%H:%M:%S")
                except ValueError:
                    continue
                marks[(str(symbol).upper(), str(source_name))] = parsed.replace(
                    tzinfo=timezone.utc
                )
            return marks
        except Exception as exc:
            logger.warning(
                "HistoricalStore.get_sentiment_high_water_marks failed: %s", exc
            )
            return {}

    @staticmethod
    def _coverage_iso(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _parse_coverage_iso(raw: Any) -> Optional[datetime]:
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(str(raw))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)

    def get_sentiment_fetch_coverage(self) -> Dict[Tuple[str, str], Tuple[datetime, datetime]]:
        """Every ``(SYMBOL, source_name) -> (covered_from, covered_to)`` row of
        ``sentiment_fetch_coverage`` as tz-aware UTC datetimes. One query.

        A row whose timestamps do not parse, are naive, or are inverted
        (``covered_from > covered_to``) is skipped -- the caller then treats
        that pair as uncovered and fetches the full lookback, the safe
        direction. Returns ``{}`` on any failure (CONSTRAINT #6)."""
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    rows = conn.execute(
                        "SELECT symbol, source_name, covered_from, covered_to "
                        "FROM sentiment_fetch_coverage"
                    ).fetchall()
            out: Dict[Tuple[str, str], Tuple[datetime, datetime]] = {}
            for symbol, source_name, raw_from, raw_to in rows:
                if symbol is None or source_name is None:
                    continue
                lo = self._parse_coverage_iso(raw_from)
                hi = self._parse_coverage_iso(raw_to)
                if lo is None or hi is None or lo > hi:
                    continue
                out[(str(symbol).upper(), str(source_name))] = (lo, hi)
            return out
        except Exception as exc:
            logger.warning("HistoricalStore.get_sentiment_fetch_coverage failed: %s", exc)
            return {}

    def save_sentiment_fetch_coverage(
        self,
        symbol: str,
        source_name: str,
        covered_from: datetime,
        covered_to: datetime,
    ) -> bool:
        """Upsert one ``(SYMBOL, source_name)`` coverage interval. Refuses
        (``False``) naive or inverted bounds rather than storing a marker
        that would hide a gap. Never raises (CONSTRAINT #6)."""
        try:
            if (
                not isinstance(covered_from, datetime)
                or not isinstance(covered_to, datetime)
                or covered_from.tzinfo is None
                or covered_to.tzinfo is None
                or covered_from > covered_to
            ):
                logger.warning(
                    "HistoricalStore.save_sentiment_fetch_coverage(%s, %s): refusing "
                    "invalid interval [%r, %r].",
                    symbol, source_name, covered_from, covered_to,
                )
                return False
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        "INSERT OR REPLACE INTO sentiment_fetch_coverage "
                        "(symbol, source_name, covered_from, covered_to, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            str(symbol).upper(),
                            str(source_name),
                            self._coverage_iso(covered_from),
                            self._coverage_iso(covered_to),
                            self._now_utc_iso(),
                        ),
                    )
            return True
        except Exception as exc:
            logger.warning(
                "HistoricalStore.save_sentiment_fetch_coverage(%s, %s) failed: %s",
                symbol, source_name, exc,
            )
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # Public API — rag_indexed_docs (Phase 2 PR3: RAG Portfolio Contextualizer)
    # ─────────────────────────────────────────────────────────────────────────

    def get_unindexed_sentiment_documents(
        self, since: datetime, *, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Return ``sentiment_ingestion_audit`` rows not yet in ``rag_indexed_docs``.

        Scoped to ``as_of >= since`` (caller controls the recency window) and
        excludes any ``ingest_id`` already present in ``rag_indexed_docs`` —
        this is the source query for :func:`data.rag_index.DocumentVectorStore
        .index_new_documents`. Ordered ascending by ``ingest_id`` so eviction
        (FIFO) and indexing observe the same natural order.

        Returns ``[]`` on any failure or when nothing is pending
        (CONSTRAINT #6 — never raises). Never mutates
        ``sentiment_ingestion_audit`` (read-only).
        """
        try:
            since_str = pd.Timestamp(since).isoformat()
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    """
                    SELECT ingest_id, as_of, trading_day, symbol, source_name, text_content
                    FROM sentiment_ingestion_audit
                    WHERE as_of >= ?
                      AND ingest_id NOT IN (SELECT ingest_id FROM rag_indexed_docs)
                    ORDER BY ingest_id ASC
                    """
                    + (" LIMIT ?" if limit is not None else ""),  # nosec B608
                    (since_str, limit) if limit is not None else (since_str,),
                ).fetchall()
            return [
                {
                    "ingest_id": r[0],
                    "as_of": r[1],
                    "trading_day": r[2],
                    "symbol": r[3],
                    "source_name": r[4],
                    "text_content": r[5],
                }
                for r in rows
            ]
        except Exception as exc:
            logger.warning("HistoricalStore.get_unindexed_sentiment_documents failed: %s", exc)
            return []

    def get_sentiment_documents_by_ingest_ids(
        self, ingest_ids: List[int]
    ) -> List[Dict[str, Any]]:
        """Return ``sentiment_ingestion_audit`` rows for the given ``ingest_ids``.

        Used by :func:`data.rag_index.DocumentVectorStore.search` to hydrate
        FAISS nearest-neighbor IDs back into full document metadata (symbol,
        source, text, as_of). Returns ``[]`` on any failure or an empty input
        list (CONSTRAINT #6).
        """
        if not ingest_ids:
            return []
        try:
            placeholders = ",".join("?" for _ in ingest_ids)
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    f"""
                    SELECT ingest_id, as_of, trading_day, symbol, source_name, text_content
                    FROM sentiment_ingestion_audit
                    WHERE ingest_id IN ({placeholders})
                    """,  # nosec B608
                    tuple(int(i) for i in ingest_ids),
                ).fetchall()
            return [
                {
                    "ingest_id": r[0],
                    "as_of": r[1],
                    "trading_day": r[2],
                    "symbol": r[3],
                    "source_name": r[4],
                    "text_content": r[5],
                }
                for r in rows
            ]
        except Exception as exc:
            logger.warning("HistoricalStore.get_sentiment_documents_by_ingest_ids failed: %s", exc)
            return []

    def record_rag_indexed_doc(
        self, ingest_id: int, doc_hash: str, faiss_row: int, indexed_at: Optional[str] = None
    ) -> bool:
        """INSERT OR REPLACE one ``rag_indexed_docs`` row.

        Returns ``True`` on success, ``False`` on any failure (never raises
        — CONSTRAINT #6). Idempotent on ``ingest_id`` (the primary key) so a
        re-index of the same document is a harmless no-op overwrite rather
        than a duplicate-key error.
        """
        try:
            ts = indexed_at or self._now_utc_iso()
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO rag_indexed_docs
                            (ingest_id, doc_hash, faiss_row, indexed_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (int(ingest_id), doc_hash, int(faiss_row), ts),
                    )
            return True
        except Exception as exc:
            logger.warning("HistoricalStore.record_rag_indexed_doc(%s) failed: %s", ingest_id, exc)
            return False

    def get_rag_indexed_doc_count(self) -> int:
        """Return the total row count of ``rag_indexed_docs``, or ``0`` on error."""
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute("SELECT COUNT(*) FROM rag_indexed_docs").fetchone()
            return int(row[0]) if row else 0
        except Exception as exc:
            logger.warning("HistoricalStore.get_rag_indexed_doc_count failed: %s", exc)
            return 0

    def get_oldest_rag_indexed_docs(self, n: int) -> List[tuple]:
        """Return the ``n`` oldest ``(ingest_id, faiss_row)`` pairs by ``indexed_at``.

        Used by :func:`data.rag_index.DocumentVectorStore._evict_if_needed`
        to implement FIFO eviction against ``RAG_INDEX_MAX_DOCUMENTS``.
        Returns ``[]`` on any failure or when ``n <= 0`` (CONSTRAINT #6).
        """
        if n <= 0:
            return []
        try:
            with self._lock:
                conn = self._get_conn()
                rows = conn.execute(
                    """
                    SELECT ingest_id, faiss_row FROM rag_indexed_docs
                    ORDER BY indexed_at ASC, ingest_id ASC
                    LIMIT ?
                    """,
                    (int(n),),
                ).fetchall()
            return [(int(r[0]), int(r[1])) for r in rows]
        except Exception as exc:
            logger.warning("HistoricalStore.get_oldest_rag_indexed_docs failed: %s", exc)
            return []

    def delete_rag_indexed_docs(self, ingest_ids: List[int]) -> bool:
        """Delete ``rag_indexed_docs`` rows for the given ``ingest_ids``.

        Returns ``True`` on success (including a no-op empty list), ``False``
        on any failure (never raises — CONSTRAINT #6). Does NOT touch
        ``sentiment_ingestion_audit`` — only the tracking table.
        """
        if not ingest_ids:
            return True
        try:
            from db_config import session_scope, get_dbapi_connection
            placeholders = ",".join("?" for _ in ingest_ids)
            with self._lock:
                with session_scope(self.Session) as session:
                    raw_conn = session.connection().connection
                    conn = get_dbapi_connection(raw_conn)
                    conn.execute(
                        f"DELETE FROM rag_indexed_docs WHERE ingest_id IN ({placeholders})",  # nosec B608
                        tuple(int(i) for i in ingest_ids),
                    )
            return True
        except Exception as exc:
            logger.warning("HistoricalStore.delete_rag_indexed_docs failed: %s", exc)
            return False

    @staticmethod
    def _resolve_data_engine(data_engine):
        """Resolve an injectable DataEngine or construct the real singleton."""
        if data_engine is not None:
            return data_engine
        try:
            from data_engine import DataEngine
            from settings import settings as _s
            if _s.FRED_API_KEY:
                return DataEngine(fred_api_key=_s.FRED_API_KEY)
        except Exception as exc:
            logger.debug(
                "HistoricalStore._resolve_data_engine: could not construct "
                "DataEngine: %s", exc,
            )
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # Private implementation helpers — bars
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _resolve_provider(provider):
        if provider is not None:
            return provider
        try:
            from data.market_data import get_provider
            return get_provider()
        except Exception as exc:
            logger.debug("_resolve_provider: could not load default provider: %s", exc)
            return None

    def _get_bars_db_path(
        self,
        symbol: str,
        lookback_days: int,
        provider,
    ) -> pd.DataFrame:
        """Main code path: DB read → incremental top-up → DB read.

        See ``get_bars`` for the full contract (units, in-progress-bar
        refresh, adjustment-drift re-backfill, stale marker).
        """
        from settings import settings  # avoid circular import at module top

        # One read of the setting serves both the cold start and an
        # adjustment-drift re-backfill: each asks the provider for that many
        # BARS.
        backfill_bars = int(settings.BARS_BACKFILL_DAYS)

        # Strict lookup: a failed lookup must not read as "no rows". A cold
        # start on a symbol that HAS history would upsert BARS_BACKFILL_DAYS
        # bars over it with no adjustment-drift check (an old/new-scale
        # splice after a vendor re-adjustment) and record the deep scale
        # check as done. The error propagates to get_bars' DB-error fallback
        # (an unpersisted live fetch, WARNING logged): nothing is written.
        try:
            max_date = self._latest_bar_date_strict(symbol)
        except Exception as exc:
            raise RuntimeError(
                f"latest stored bar date lookup failed ({exc}); not writing, "
                "since a cold-start backfill could splice over stored history"
            ) from exc
        # Market-timezone (America/New_York) date, NOT UTC. Daily OHLCV bars are
        # dated by the US trading day, and UTC is 4-5 hours AHEAD of ET -- a raw
        # `datetime.now(timezone.utc).date()` flips to the next calendar date
        # every evening (~8pm-midnight ET) while the US trading day hasn't
        # actually advanced, making this check wrongly conclude a trading day
        # has elapsed and attempt a top-up that isn't needed yet. For a
        # readonly=True store (e.g. pilots/rolling_beta.py) that spurious
        # top-up's write always fails ("attempt to write a readonly database"),
        # which get_bars()'s except then silently converts into a real,
        # unmocked live-provider fetch. Same ZoneInfo already used by
        # resolve_trading_day()/execution/risk_gate.py/shared/market_hours.py
        # for RTH detection -- tz-naive midnight-normalized to match the
        # tz-naive normalized bar dates returned by latest_bar_date().
        # _now_et() is the module's clock seam (tests pin it).
        now_et = _now_et()
        today = pd.Timestamp(now_et.date())

        # True when at least one NYSE session has elapsed since max_date: the
        # only case in which a failed fetch can leave the served rows behind.
        topup_due = False
        if max_date is None:
            fetch_days = backfill_bars
            logger.info(
                "HistoricalStore: cold-start backfill %d bars for %s.",
                fetch_days, symbol,
            )
        else:
            # NYSE sessions (holidays.NYSE: open on Columbus/Veterans Day,
            # closed on Good Friday) in (max_date, today]. Today counts only
            # once its session has opened: before 09:30 ET no bar for today
            # can exist, so counting it made every pre-market cycle refetch
            # every symbol (twice: data step, then execution step) for no new
            # data (review 2026-11-23).
            session_today = (
                today if (now_et.hour, now_et.minute) >= _SESSION_OPEN_ET
                else today - pd.Timedelta(days=1)
            )
            elapsed_trading_days = _elapsed_nyse_sessions(max_date, session_today)

            if elapsed_trading_days <= 0:
                # No session elapsed. The last stored bar can still be the
                # in-progress bar an intraday cycle stored; without a refresh
                # it would stay frozen at that intraday value for the rest of
                # the day (max_date == today keeps elapsed at 0). A readonly
                # store keeps serving the DB: no network call from an API
                # handler just to refresh an intraday bar.
                if self._readonly or not self._last_bar_needs_refresh(
                    symbol, max_date, today, now_et=now_et
                ):
                    logger.debug(
                        "HistoricalStore: skipping incremental top-up for %s. "
                        "No trading days elapsed since %s.",
                        symbol, max_date.date(),
                    )
                    return self._mark_if_partial(
                        self._read_from_db(symbol, lookback_days), symbol, now_et
                    )
                fetch_days = _PARTIAL_BAR_REFRESH_BARS
                logger.info(
                    "HistoricalStore: refreshing in-progress bar %s for %s "
                    "(stored before the %02d:%02d ET final cutoff).",
                    max_date.date(), symbol, *_BAR_FINAL_CUTOFF_ET,
                )
            else:
                topup_due = True
                delta_cal = (today - max_date).days
                fetch_days = max(delta_cal + 5, 7)
                logger.info(
                    "HistoricalStore: incremental top-up %d days for %s (last bar: %s).",
                    fetch_days, symbol, max_date.date(),
                )

        # A readonly instance can never persist a top-up -- self._upsert_bars
        # below would always raise OperationalError ("attempt to write a
        # readonly database"), caught only by get_bars()'s own outer
        # try/except, which then fell back to ANOTHER, WIDER live fetch of the
        # whole window. So the readonly path never attempts the write. Since
        # FMP PR 4 it fetches only the same top-up window the write path
        # would (fetch_days bars) and serves the stored rows plus that tail,
        # cached per symbol for 55 minutes while the DB's last bar is
        # unchanged (_serve_readonly_with_tail), for every readonly caller
        # (pilots/rolling_beta.py, api/metrics_api.py, api/data_api.py,
        # api/pilots_api.py's attribution helper, pilots/simulation.py,
        # pilots/calibration.py, pipeline/advisory_inputs.py). A tail that
        # cannot be spliced (drift, substitute, non-primary) and a symbol with
        # no stored rows still get one whole-window fetch, asked as a BAR
        # count (_bar_count_for_calendar_window) and trimmed to the calendar
        # window _read_from_db serves.
        if self._readonly:
            if provider is not None:
                logger.debug(
                    "HistoricalStore.get_bars(%s): readonly store, cache "
                    "needs a top-up it can't persist -- skipping the write "
                    "attempt, serving stored rows plus the missing tail.",
                    symbol,
                )
                return self._serve_readonly_with_tail(
                    symbol, lookback_days, provider, now_et,
                    max_date=max_date, fetch_days=fetch_days, topup_due=topup_due,
                )
            return self._serve_db_bars(
                symbol, lookback_days, now_et,
                behind=topup_due, reason="no bars provider available",
            )

        if provider is None:
            return self._serve_db_bars(
                symbol, lookback_days, now_et,
                behind=topup_due, reason="no bars provider available",
            )

        # A fallback frame served (never stored) for this window within the
        # last _FALLBACK_FRAME_CACHE_TTL_SECONDS is served again with no
        # network: during an FMP outage each symbol costs one fallback window
        # per hourly cycle, not one per call.
        cached = _fallback_frame_cache_get(symbol, lookback_days)
        if cached is not None:
            logger.debug(
                "HistoricalStore: %s served from the unstored fallback-frame "
                "cache (source=%s); no provider call.",
                symbol, _attrs_source(cached),
            )
            return self._mark_if_behind(
                cached, symbol, now_et, behind=True,
                reason="the cached fallback bars frame is missing completed session(s)",
            )

        # One-time deep scale check (write mode only; the readonly path
        # returned above). A fetch is happening anyway, so for a symbol whose
        # stored history has never been compared as a whole with the vendor's
        # current scale, make that ONE call cover the whole stored span: a
        # splice stored before the drift check existed sits deep in history
        # where the short top-up window never looks. Already-checked symbols
        # keep the short window (no extra cost).
        deep_check = (
            max_date is not None
            and not self._scale_checked(symbol)
            and not _deep_check_deferred(symbol, now_et)
        )
        if deep_check:
            fetch_days = self._scale_check_bars(symbol, today, backfill_bars)
            logger.info(
                "HistoricalStore: one-time deep scale check for %s: fetching %d "
                "bars to compare its whole stored history with the provider's.",
                symbol, fetch_days,
            )

        raw_df = self._live_fetch(symbol, fetch_days, provider)
        if raw_df.empty:
            return self._serve_db_bars(
                symbol, lookback_days, now_et,
                behind=topup_due, reason="the bars provider failed or returned no bars",
            )
        if _is_substituted(raw_df):
            # The primary vendor's frame is frozen and the chain substituted a
            # fresher fallback frame whole. Serve it for this call, never
            # store it, and skip the drift / deep scale checks (they compare
            # against FMP-scale rows and would "repair" them onto the
            # fallback's scale). No scale-check row is recorded -- nothing was
            # compared with real primary data, so it is not marked passed --
            # but the deep fetch is not repeated every top-up while the
            # primary stays frozen: deferred to the next ET day.
            if deep_check:
                _defer_deep_check(symbol, now_et)
            return self._serve_substituted_bars(
                symbol, raw_df, fetch_days, lookback_days, provider, now_et,
                topup_due=topup_due,
            )
        if _is_unstorable_fallback(raw_df):
            # The chain moved past the primary (FMP) for a reason that does
            # not mean "FMP has no data for this symbol" (an outage, an error):
            # the frame is on another vendor's adjustment scale. Same handling
            # as a substitute: served whole, never stored, no drift repair, no
            # scale-check record. Checked before the drift check, so a
            # refused write never reaches get_bars' "DB path failed" fallback.
            return self._serve_unstored_fallback(
                symbol, raw_df, fetch_days, lookback_days, provider, now_et,
                topup_due=topup_due,
            )

        if max_date is not None:
            drift = self._adjustment_drift(symbol, raw_df)
            if drift is not None and deep_check:
                gap, gap_date = drift
                logger.warning(
                    "HistoricalStore: one-time deep scale check found a pre-existing "
                    "splice in %s: stored Close differs from the provider's by "
                    "%.3f%% on %s (tolerance %.3f%%), i.e. rows stored at an older "
                    "adjustment scale. Replacing the symbol's rows with the %d "
                    "bars just fetched.",
                    symbol, gap * 100.0, gap_date,
                    _ADJUSTMENT_DRIFT_TOLERANCE * 100.0, len(raw_df),
                )
                try:
                    # The whole stored span was just fetched: replace with
                    # that frame (no second fetch).
                    self._replace_all_bars(
                        symbol, raw_df, source=_bars_source_label(raw_df, provider)
                    )
                except Exception as exc:  # noqa: BLE001 - dead-letter: keep the old rows
                    logger.warning(
                        "HistoricalStore: deep scale check repair write for %s failed "
                        "(%s); the stored rows were left unchanged and the check "
                        "will be retried.",
                        symbol, exc,
                    )
                    return self._serve_db_bars(
                        symbol, lookback_days, now_et,
                        behind=True, always_stale=True,
                        reason=(
                            "a pre-existing adjustment splice was found and the "
                            "repair write failed (stored rows kept)"
                        ),
                    )
                self._record_scale_check(symbol)
                return self._mark_if_behind(
                    self._mark_if_partial(
                        self._read_from_db(symbol, lookback_days), symbol, now_et
                    ),
                    symbol, now_et,
                    behind=topup_due,
                    reason="the bars provider returned no bar for the missing session(s)",
                )
            if drift is not None:
                gap, gap_date = drift
                # Size the re-backfill to the whole stored span (as the deep
                # scale check does): it replaces ALL of the symbol's rows, so a
                # plain BARS_BACKFILL_DAYS fetch would drop stored history older
                # than that window, which long-lookback readers (750+ calendar
                # days) still use.
                rebackfill_bars = self._scale_check_bars(symbol, today, backfill_bars)
                logger.warning(
                    "HistoricalStore: %s stored Close differs from the provider's "
                    "by %.3f%% on %s (tolerance %.3f%%): the vendor re-adjusted "
                    "its history (split or ex-dividend). Re-backfilling %d bars "
                    "instead of splicing the top-up onto old-scale rows.",
                    symbol, gap * 100.0, gap_date,
                    _ADJUSTMENT_DRIFT_TOLERANCE * 100.0, rebackfill_bars,
                )
                if self._rebackfill_bars(symbol, rebackfill_bars, provider):
                    # Every stored row now shares the vendor's current scale.
                    self._record_scale_check(symbol)
                    return self._mark_if_behind(
                        self._mark_if_partial(
                            self._read_from_db(symbol, lookback_days), symbol, now_et
                        ),
                        symbol, now_et,
                        behind=topup_due,
                        reason="the re-backfill returned no bar for the missing session(s)",
                    )
                return self._serve_db_bars(
                    symbol, lookback_days, now_et,
                    behind=True, always_stale=True,
                    reason=(
                        "adjustment drift detected and the re-backfill failed "
                        "(stored rows kept, mismatched top-up not applied)"
                    ),
                )

        self._upsert_bars(symbol, raw_df, source=_bars_source_label(raw_df, provider))
        if max_date is None or deep_check:
            # A cold start stored one fetch (one scale); a deep check found
            # the whole stored span on the vendor's current scale.
            self._record_scale_check(symbol)
        # A vendor can answer the top-up with bars yet none for the missing
        # session(s) (a lagging EOD feed): the store is then exactly as far
        # behind as after a failed fetch, so the same stale rule applies.
        return self._mark_if_behind(
            self._mark_if_partial(
                self._read_from_db(symbol, lookback_days), symbol, now_et
            ),
            symbol, now_et,
            behind=topup_due,
            reason="the bars provider returned no bar for the missing session(s)",
        )

    def _merge_tail(self, symbol: str, lookback_days: int, tail: pd.DataFrame) -> pd.DataFrame:
        """The stored window plus *tail* (rows a readonly store fetched but
        cannot persist): the tail's rows win on any date both hold, except a
        row with a missing price over a final stored one, exactly as a
        write-mode upsert would leave the table. Trimmed to the window."""
        db = self._read_from_db(symbol, lookback_days)
        if tail is None or tail.empty:
            return db
        t = tail.copy()
        t.index = pd.DatetimeIndex(t.index)
        t = t[[c for c in _DF_COLUMNS if c in t.columns]]
        if db.empty:
            out = t
        else:
            gone = self._unconfirmed_dates(symbol, t)
            if gone:
                db = db[~db.index.strftime("%Y-%m-%d").isin(gone)]
            out = join_bars(
                db, t, settled=self._final_stored_dates(symbol, t), label=symbol
            )
        out.attrs = {}
        return _trim_to_lookback(out, lookback_days)

    def _serve_readonly_with_tail(
        self,
        symbol: str,
        lookback_days: int,
        provider,
        now_et: datetime,
        *,
        max_date: Optional[pd.Timestamp],
        fetch_days: int,
        topup_due: bool,
    ) -> pd.DataFrame:
        """A readonly store that is behind (FMP PR 4): serve the stored rows
        plus at most the missing tail, never the whole window again.

        * A fresh per-symbol entry (``_READONLY_TAIL_CACHE``, 55 min, only
          while the DB's last bar is unchanged: a daemon top-up invalidates
          it) is served with no provider call, for any window.
        * With history stored, only the top-up window (*fetch_days* bars, the
          same request the write path makes) is fetched. It is merged onto the
          stored rows when it is a primary-source frame that agrees with the
          stored closes (the same ``_adjustment_drift`` check, a read).
        * A drifted, substituted or non-primary tail is never spliced onto
          stored rows: the whole window is fetched (with the right BAR count,
          ``_bar_count_for_calendar_window``) and served alone, as before; so
          is a symbol with no stored rows. That frame is cached too.
        * A failed fetch serves the stored rows under the stale rule.
        """
        cached = _readonly_cache_get(symbol, lookback_days, max_date)
        if cached is not None:
            kind, frame = cached
            served = (
                self._merge_tail(symbol, lookback_days, frame) if kind == "tail"
                else _trim_to_lookback(frame, lookback_days)
            )
            if not served.empty:
                return self._mark_if_behind(
                    served, symbol, now_et, behind=topup_due,
                    reason="the bars provider returned no bar for the missing session(s)",
                )
        if max_date is not None:
            tail = self._live_fetch(symbol, fetch_days, provider)
            if tail.empty:
                return self._serve_db_bars(
                    symbol, lookback_days, now_et,
                    behind=topup_due, reason="the bars provider failed or returned no bars",
                )
            if (
                not _is_substituted(tail) and not _is_unstorable_fallback(tail)
                and self._adjustment_drift(symbol, tail) is None
            ):
                _readonly_cache_put(symbol, max_date, "tail", tail, None)
                return self._mark_if_behind(
                    self._merge_tail(symbol, lookback_days, tail), symbol, now_et,
                    behind=topup_due,
                    reason="the bars provider returned no bar for the missing session(s)",
                )
            logger.info(
                "HistoricalStore: readonly top-up for %s is not spliceable onto the "
                "stored rows (drift, substitute or non-primary source); fetching the "
                "whole window instead.", symbol,
            )
        live = _trim_to_lookback(
            self._live_fetch(symbol, _bar_count_for_calendar_window(lookback_days), provider),
            lookback_days,
        )
        if not live.empty:
            _readonly_cache_put(symbol, max_date, "whole", live, _bars_lookback_cutoff(lookback_days))
            return self._mark_if_behind(
                live, symbol, now_et, behind=topup_due,
                reason="the bars provider returned no bar for the missing session(s)",
            )
        # The live fetch failed: serve the stored rows (marked stale under the
        # same rule as a write-mode store) rather than an empty frame while
        # the store holds the symbol's history.
        return self._serve_db_bars(
            symbol, lookback_days, now_et,
            behind=topup_due, reason="the bars provider failed or returned no bars",
        )

    def _mark_if_partial(
        self, df: pd.DataFrame, symbol: str, now_et: datetime
    ) -> pd.DataFrame:
        """Mark a DB-served *df* whose last bar is a mid-session snapshot that
        is now past its day's final cutoff (``df.attrs[PARTIAL_BAR_ATTR]``).

        Marked only when the last bar's STORED ``fetched_at`` shows it was not
        final when stored (``_bar_was_final``) AND *now_et* is past that bar
        date's cutoff (a later ET date, or the same date at/after
        ``_BAR_FINAL_CUTOFF_ET``). Intraday on the bar's own date the
        in-progress bar is expected, and a successful post-cutoff refresh
        stores a final ``fetched_at``, so neither is marked. Disclosure only
        (never stale). Never raises (CONSTRAINT #6): any error leaves *df*
        unmarked.
        """
        try:
            if df is None or df.empty:
                return df
            last_bar = _last_served_day(df)
            bar_day = last_bar.date()
            now_day = now_et.date()
            if now_day < bar_day or (
                now_day == bar_day and not _past_bar_final_cutoff(now_et)
            ):
                return df
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT fetched_at FROM price_bars WHERE symbol = ? AND date = ?",
                    (symbol, last_bar.strftime("%Y-%m-%d")),
                ).fetchone()
            if row is None or _bar_was_final(last_bar, row[0]):
                return df
            last_iso = last_bar.strftime("%Y-%m-%d")
            df.attrs[PARTIAL_BAR_ATTR] = last_iso
            logger.warning(
                "HistoricalStore: serving a PARTIAL last bar for %s (%s) -- it "
                "was stored mid-session and no post-close refresh succeeded; "
                "the price is real but not final.",
                symbol, last_iso,
            )
        except Exception as exc:  # noqa: BLE001 - disclosure must never break a read
            logger.debug("_mark_if_partial(%s) failed: %s", symbol, exc)
        return df

    def _fallback_window(
        self, symbol: str, raw_df: pd.DataFrame, fetch_days: int, lookback_days: int, provider,
    ) -> pd.DataFrame:
        """The caller's whole window from ONE vendor for an unstored fallback
        frame (*raw_df* answered the store's own *fetch_days*-bar request).

        * *raw_df* already covers the window: it is used as is.
        * FMP PR 4: a frame kept from an earlier cycle (up to
          ``_FALLBACK_FRAME_REUSE_SECONDS``) for this symbol, from the same
          vendor and agreeing with *raw_df* on their common dates, gets
          *raw_df* spliced on (:func:`_splice_same_vendor_tail`): only the
          missing tail was requested.
        * Otherwise the whole window is re-requested, with the right BAR
          count (``_bar_count_for_calendar_window``).
        Trimmed to the calendar window."""
        if int(fetch_days) >= int(lookback_days):
            frame = raw_df
        else:
            reusable = _fallback_frame_cache_reusable(symbol, lookback_days)
            frame = None if reusable is None else _splice_same_vendor_tail(
                reusable[1], raw_df, kept_stored_at=reusable[0]
            )
            if frame is not None:
                logger.info(
                    "HistoricalStore: %s fallback frame extended with this cycle's top-up "
                    "(same vendor, closes agree); the whole window was not re-requested.",
                    symbol,
                )
            else:
                frame = self._live_fetch(
                    symbol, _bar_count_for_calendar_window(lookback_days), provider
                )
        return _trim_to_lookback(frame, lookback_days)

    def _serve_substituted_bars(
        self,
        symbol: str,
        raw_df: pd.DataFrame,
        fetch_days: int,
        lookback_days: int,
        provider,
        now_et: datetime,
        *,
        topup_due: bool,
    ) -> pd.DataFrame:
        """Serve a substituted (``SUBSTITUTED_BARS_ATTR``) frame WITHOUT
        writing it.

        *raw_df* answered the store's own request (``fetch_days`` bars: a
        small top-up window, or a cold-start backfill). When that is smaller
        than the caller's window, the window is re-requested from the
        provider (``lookback_days`` bars, trimmed to the calendar window, the
        same fetch the readonly path makes) so the caller gets one vendor's
        whole history, never a fallback tail on top of stored FMP rows. The
        served frame is marked stale under the usual rule if it too leaves a
        completed session missing. When the re-request fails or is no longer
        a substitute, the stored rows are served under the normal stale rule.
        """
        info = raw_df.attrs.get(SUBSTITUTED_BARS_ATTR)
        logger.info(
            "HistoricalStore: %s served a substituted bars frame (%s); serving it "
            "for this call only, NOT writing it to price_bars.",
            symbol, info,
        )
        self._alert_if_primary_frozen(symbol, info, now_et)
        frame = self._fallback_window(symbol, raw_df, fetch_days, lookback_days, provider)
        if frame.empty or not _is_substituted(frame):
            return self._serve_db_bars(
                symbol, lookback_days, now_et,
                behind=topup_due,
                reason=(
                    "the primary bars vendor's frame is frozen and the "
                    "substitute frame could not be re-fetched for the full window"
                ),
            )
        _fallback_frame_cache_put(symbol, lookback_days, frame)
        return self._mark_if_behind(
            frame, symbol, now_et, behind=True,
            reason="the substituted bars frame is also missing completed session(s)",
        )

    def _serve_unstored_fallback(
        self,
        symbol: str,
        raw_df: pd.DataFrame,
        fetch_days: int,
        lookback_days: int,
        provider,
        now_et: datetime,
        *,
        topup_due: bool,
    ) -> pd.DataFrame:
        """Serve a non-primary frame (``_is_unstorable_fallback``) WITHOUT
        writing it, exactly like :meth:`_serve_substituted_bars`.

        When the store's own request (``fetch_days`` bars) was smaller than
        the caller's window, the window is re-requested once, so the caller
        gets one vendor's whole window, never a fallback tail on top of
        stored FMP rows. The served frame is cached for
        ``_FALLBACK_FRAME_CACHE_TTL_SECONDS``. When the re-request fails or
        comes back as a frame the store may keep, the stored rows are served
        under the normal stale rule (the next call tops up as usual).
        """
        attrs = getattr(raw_df, "attrs", None) or {}
        logger.info(
            "HistoricalStore: %s bars were served by %s, not the primary %s "
            "(primary skipped: %s); serving them for this call only, NOT "
            "writing them to price_bars.",
            symbol, _attrs_source(raw_df) or "an unknown backend",
            attrs.get(BARS_PRIMARY_ATTR), attrs.get(PRIMARY_SKIP_ATTR) or "unknown",
        )
        frame = self._fallback_window(symbol, raw_df, fetch_days, lookback_days, provider)
        if frame.empty or not _is_unstorable_fallback(frame):
            return self._serve_db_bars(
                symbol, lookback_days, now_et,
                behind=topup_due,
                reason=(
                    "the primary bars vendor was skipped and the fallback frame "
                    "could not be re-fetched for the full window"
                ),
            )
        _fallback_frame_cache_put(symbol, lookback_days, frame)
        return self._mark_if_behind(
            frame, symbol, now_et, behind=True,
            reason="the fallback bars frame is also missing completed session(s)",
        )

    def _alert_if_primary_frozen(self, symbol: str, info: Any, now_et: datetime) -> Optional[int]:
        """Count the completed NYSE sessions since the primary vendor's last
        bar (``info["primary_last_bar_date"]``) and, at
        ``_FROZEN_PRIMARY_ALERT_SESSIONS`` or more, alert the operator at most
        once per symbol per ET day. Returns the count (None if unknown).
        Observability only; never raises (CONSTRAINT #6)."""
        try:
            primary_last = info.get("primary_last_bar_date") if isinstance(info, dict) else None
            if not primary_last:
                return None
            frozen_sessions = _completed_sessions_after(pd.Timestamp(primary_last), now_et)
            if frozen_sessions < _FROZEN_PRIMARY_ALERT_SESSIONS:
                return frozen_sessions
            source = info.get("primary_source") or "primary vendor"
            from observability.daily_alert_guard import send_once_per_day

            # ONE key for the whole universe: a vendor-wide freeze must not
            # send one alert per symbol. The first frozen symbol of the day
            # is named; the rest log a WARNING once per symbol per day here.
            claimed = send_once_per_day(
                "frozen_primary_bars",
                "WARNING",
                f"{symbol}: {source} daily bars frozen at {primary_last} for "
                f"{frozen_sessions} completed sessions. Cycles serve a substitute "
                f"frame ({info.get('served_last_bar_date')}) that is never stored, so "
                "price_bars stays stale until the vendor catches up. Other frozen "
                "symbols are in the daemon log (one WARNING each per day).",
                extra={"symbol": symbol, "primary_last_bar_date": str(primary_last),
                       "frozen_sessions": frozen_sessions},
                now=now_et,
            )
            # WARNING only when today's alert is dispatched (once per symbol
            # per ET day); every other cycle repeats it at INFO, so this adds
            # no per-cycle WARNING noise.
            day_key = (symbol, now_et.date().isoformat())
            with _FROZEN_WARNED_LOCK:
                first_today = day_key not in _FROZEN_WARNED
                _FROZEN_WARNED.add(day_key)
            logger.log(
                logging.WARNING if (claimed or first_today) else logging.INFO,
                "HistoricalStore: %s's %s bars have been frozen at %s for %d completed "
                "session(s); every cycle re-fetches and serves a substitute without "
                "advancing price_bars.", symbol, source, primary_last, frozen_sessions,
            )
            return frozen_sessions
        except Exception as exc:  # noqa: BLE001 - observability must never break a read
            logger.debug("_alert_if_primary_frozen(%s) failed: %s", symbol, exc)
            return None

    def _mark_if_behind(
        self,
        df: pd.DataFrame,
        symbol: str,
        now_et: datetime,
        *,
        behind: bool,
        reason: str,
    ) -> pd.DataFrame:
        """Mark *df* stale when a top-up was due (``behind``), or its latest
        row has no close, and its last close still leaves a COMPLETED NYSE
        session missing. Silent (no log) when
        nothing is missing, so a successful top-up logs nothing extra."""
        if df.empty:
            return df
        last_bar = _last_served_day(df)
        if not behind and last_bar == pd.Timestamp(df.index[-1]).normalize():
            return df
        if _completed_sessions_after(last_bar, now_et) <= 0:
            return df
        last_iso = last_bar.strftime("%Y-%m-%d")
        df.attrs[STALE_BARS_ATTR] = last_iso
        logger.warning(
            "HistoricalStore: serving STALE bars for %s -- %s; last bar %s.",
            symbol, reason, last_iso,
        )
        return df

    def _serve_db_bars(
        self,
        symbol: str,
        lookback_days: int,
        now_et: datetime,
        *,
        behind: bool,
        reason: str,
        always_stale: bool = False,
    ) -> pd.DataFrame:
        """Serve the stored window when the store could not bring it current.

        ``behind`` -- an NYSE session elapsed since the last stored bar (a
        top-up was due). The frame is marked ``df.attrs[STALE_BARS_ATTR]`` and
        a WARNING logged when a COMPLETED session is missing (an elapsed
        session whose bar should be final by now), or unconditionally with
        ``always_stale`` (an adjustment-drift re-backfill failed, so the stored
        rows are known to disagree with the vendor). A missing in-progress bar
        alone (a pre-open or intraday cycle whose only gap is today) is not
        stale, and neither is a failed refresh of an in-progress bar
        (``behind=False``).
        """
        df = self._mark_if_partial(
            self._read_from_db(symbol, lookback_days), symbol, now_et
        )
        if df.empty or not (behind or always_stale):
            return df
        last_bar = _last_served_day(df)
        if always_stale:
            last_iso = last_bar.strftime("%Y-%m-%d")
            df.attrs[STALE_BARS_ATTR] = last_iso
            logger.warning(
                "HistoricalStore: serving STALE bars for %s -- %s; last bar %s.",
                symbol, reason, last_iso,
            )
            return df
        if _completed_sessions_after(last_bar, now_et) <= 0:
            logger.info(
                "HistoricalStore: %s for %s; serving stored bars through %s "
                "(only today's in-progress session is missing, not stale).",
                reason, symbol, last_bar.date(),
            )
            return df
        return self._mark_if_behind(df, symbol, now_et, behind=True, reason=reason)

    def _last_bar_needs_refresh(
        self,
        symbol: str,
        max_date: pd.Timestamp,
        today: pd.Timestamp,
        now_et: Optional[datetime] = None,
    ) -> bool:
        """True when the last stored bar (dated *max_date*, an NYSE session no
        later than *today*) was still in progress when it was stored: fetched
        on its own ET date before the final cutoff (``_bar_was_final``).

        Refresh window (``settings.BARS_INTRADAY_REFRESH_MINUTES``, default
        180; 0 = refresh every call, the behaviour before 2026-12): an
        in-progress bar stored less than that many minutes ago is served from
        the DB, so the hourly cycles do not refetch today's partial bar for
        every symbol every hour. It never delays the post-close refresh: once
        *now_et* is past the bar date's final cutoff, a bar stored before the
        cutoff is refreshed whatever its age. A stored time that cannot be
        read, or that lies in the future, falls back to refreshing.
        Never raises -- a failed lookup means no refresh (serve the DB)."""
        if max_date > today or not _is_nyse_session(max_date):
            return False
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT fetched_at FROM price_bars WHERE symbol = ? AND date = ?",
                    (symbol, max_date.strftime("%Y-%m-%d")),
                ).fetchone()
        except Exception as exc:
            logger.debug("_last_bar_needs_refresh(%s) failed: %s", symbol, exc)
            return False
        if row is None:
            return False
        if _bar_was_final(max_date, row[0]):
            return False
        return not self._in_progress_bar_is_recent(max_date, row[0], now_et)

    @staticmethod
    def _in_progress_bar_is_recent(
        bar_date: pd.Timestamp, fetched_at: Any, now_et: Optional[datetime],
    ) -> bool:
        """True when an in-progress bar was stored less than
        ``BARS_INTRADAY_REFRESH_MINUTES`` ago and *now_et* is still before the
        bar date's final cutoff (see ``_last_bar_needs_refresh``). Never raises;
        any doubt is False (refresh)."""
        try:
            from settings import settings

            window_min = float(settings.BARS_INTRADAY_REFRESH_MINUTES)
            if not (window_min > 0.0):
                return False
            now = now_et if now_et is not None else _now_et()
            bar_day = pd.Timestamp(bar_date).date()
            if now.date() > bar_day or (
                now.date() == bar_day and _past_bar_final_cutoff(now)
            ):
                return False  # the one post-close refresh is never deferred
            fetched = datetime.fromisoformat(str(fetched_at))
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            age_min = (now - fetched).total_seconds() / 60.0
            return 0.0 <= age_min < window_min
        except Exception as exc:  # noqa: BLE001 - doubt means refresh
            logger.debug("_in_progress_bar_is_recent failed: %s", exc)
            return False

    def _scale_checked(self, symbol: str) -> bool:
        """True when *symbol*'s whole stored history has been deep-checked at
        ``_SCALE_CHECK_VERSION`` or later (``price_bars_scale_check``).

        A lookup error returns True: this call then skips the deep check and
        behaves exactly as before the check existed (short top-up window, no
        extra network). Returning False instead would turn a broken table into
        a full-history fetch on EVERY call for every symbol. The check is
        simply retried on a later call once the lookup works.
        """
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT version FROM price_bars_scale_check WHERE symbol = ?",
                    (symbol,),
                ).fetchone()
        except Exception as exc:
            logger.debug("_scale_checked(%s) failed (%s); skipping the deep check.", symbol, exc)
            return True
        if row is None or row[0] is None:
            return False
        try:
            return int(row[0]) >= _SCALE_CHECK_VERSION
        except (TypeError, ValueError):
            return False

    def _record_scale_check(self, symbol: str) -> None:
        """Record that *symbol*'s whole stored history is on the vendor's
        current scale (version ``_SCALE_CHECK_VERSION``). Never raises: a
        failed write only means the deep check runs again next time."""
        try:
            from db_config import session_scope, get_dbapi_connection
            with self._lock:
                with session_scope(self.Session) as session:
                    conn = get_dbapi_connection(session.connection().connection)
                    conn.execute(
                        "INSERT OR REPLACE INTO price_bars_scale_check "
                        "(symbol, version, checked_at) VALUES (?, ?, ?)",
                        (symbol, _SCALE_CHECK_VERSION, _bars_fetched_at_iso()),
                    )
        except Exception as exc:
            logger.warning(
                "HistoricalStore: could not record the scale check for %s (%s); "
                "it will run again on the next top-up.",
                symbol, exc,
            )

    def _scale_check_bars(self, symbol: str, today: pd.Timestamp, backfill_bars: int) -> int:
        """Bars to request for the deep scale check: the NYSE sessions from
        *symbol*'s FIRST stored bar through *today* plus a small margin, and
        never fewer than *backfill_bars*. Covering the whole stored span lets
        the check see a splice at any depth, and lets a repair replace the
        symbol's rows without dropping stored history that long-lookback
        readers use (several callers read 750+ calendar days, more than one
        ``BARS_BACKFILL_DAYS`` fetch covers). Falls back to *backfill_bars*
        on a lookup error. Never raises."""
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT MIN(date) FROM price_bars WHERE symbol = ?", (symbol,)
                ).fetchone()
            if not row or not row[0]:
                return backfill_bars
            first = pd.Timestamp(row[0]).normalize()
            # _elapsed_nyse_sessions counts (start, today]; start the day
            # before the first bar so its own session is included.
            span = _elapsed_nyse_sessions(first - pd.Timedelta(days=1), today)
            return max(backfill_bars, int(span) + _SCALE_CHECK_MARGIN_BARS)
        except Exception as exc:  # noqa: BLE001 - fall back to the standard backfill size
            logger.debug("_scale_check_bars(%s) failed: %s", symbol, exc)
            return backfill_bars

    def _adjustment_drift(
        self, symbol: str, fetched: pd.DataFrame
    ) -> Optional[Tuple[float, str]]:
        """Compare a fresh top-up's Close with the stored Close on the dates
        both cover.

        Only stored rows that were FINAL when stored take part (a row fetched
        on its own date before the final cutoff may have been an in-progress
        bar, whose differing close is expected). A date counts as a mismatch
        when its relative gap exceeds ``_ADJUSTMENT_DRIFT_TOLERANCE`` AND its
        absolute gap exceeds ``_ADJUSTMENT_DRIFT_ABS_FLOOR``. Returns
        ``(worst relative gap, its date)`` or ``None`` when nothing breaches.
        A DB error propagates (get_bars then serves a live, unpersisted
        fetch) rather than letting an unchecked top-up be spliced in.
        """
        if fetched is None or fetched.empty or "Close" not in fetched.columns:
            return None
        try:
            f_dates = pd.to_datetime(fetched.index).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        f_close = pd.Series(
            pd.to_numeric(fetched["Close"], errors="coerce").to_numpy(dtype=float),
            index=f_dates,
        )
        f_close = f_close[~f_close.index.duplicated(keep="last")]
        if f_close.empty:
            return None

        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                "SELECT date, close, fetched_at FROM price_bars "
                "WHERE symbol = ? AND date >= ? AND date <= ?",
                (symbol, f_close.index.min(), f_close.index.max()),
            ).fetchall()
        final = [(d, c) for d, c, fa in rows if c is not None and _bar_was_final(d, fa)]
        if not final:
            return None
        s_close = pd.Series(
            [c for _, c in final], index=[d for d, _ in final], dtype=float
        )
        common = s_close.index.intersection(f_close.index)
        if common.empty:
            return None
        stored = s_close.loc[common]
        fresh = f_close.loc[common]
        valid = stored.notna() & fresh.notna() & (stored.abs() >= 1e-12)
        stored, fresh = stored[valid], fresh[valid]
        if stored.empty:
            return None
        abs_gap = (fresh - stored).abs()
        rel_gap = abs_gap / stored.abs()
        breach = (rel_gap > _ADJUSTMENT_DRIFT_TOLERANCE) & (abs_gap > _ADJUSTMENT_DRIFT_ABS_FLOOR)
        if not breach.any():
            return None
        worst = rel_gap[breach].idxmax()
        return float(rel_gap[worst]), str(worst)

    def _rebackfill_bars(self, symbol: str, n_bars: int, provider) -> bool:
        """Fetch a full *n_bars* history and replace ALL of *symbol*'s stored
        rows with it in one transaction. Returns False -- leaving the stored
        rows untouched -- when the fetch fails/returns nothing or the write
        fails. Never raises."""
        fresh = self._live_fetch(symbol, n_bars, provider)
        if fresh.empty:
            logger.warning(
                "HistoricalStore: adjustment re-backfill for %s returned no bars; "
                "keeping the stored rows and NOT applying the mismatched top-up.",
                symbol,
            )
            return False
        if _is_substituted(fresh):
            logger.warning(
                "HistoricalStore: adjustment re-backfill for %s was answered by a "
                "substituted fallback frame (%s); it is never stored, so the "
                "stored rows are kept.",
                symbol, fresh.attrs.get(SUBSTITUTED_BARS_ATTR),
            )
            return False
        if _is_unstorable_fallback(fresh):
            logger.warning(
                "HistoricalStore: adjustment re-backfill for %s was answered by %s, "
                "not the primary %s (primary skipped: %s); it is never stored, so "
                "the stored rows are kept.",
                symbol, _attrs_source(fresh) or "an unknown backend",
                fresh.attrs.get(BARS_PRIMARY_ATTR), fresh.attrs.get(PRIMARY_SKIP_ATTR),
            )
            return False
        try:
            self._replace_all_bars(symbol, fresh, source=_bars_source_label(fresh, provider))
        except Exception as exc:  # noqa: BLE001 - dead-letter: keep the old rows
            logger.warning(
                "HistoricalStore: adjustment re-backfill write for %s failed (%s); "
                "the stored rows were left unchanged.",
                symbol, exc,
            )
            return False
        logger.warning(
            "HistoricalStore: re-backfilled %s with %d bars (%s .. %s) after an "
            "adjustment drift; every stored row now shares the vendor's current scale.",
            symbol, len(fresh),
            pd.Timestamp(fresh.index[0]).date(), pd.Timestamp(fresh.index[-1]).date(),
        )
        return True

    def _live_fetch(self, symbol: str, lookback_days: int, provider) -> pd.DataFrame:
        """Fetch bars from the provider; return empty DataFrame on any failure.

        *lookback_days* is passed through as the providers read it: a BAR
        count. The serving backend's label (``df.attrs["source"]``, set by
        ``data/market_data.py``) is read before reshaping and kept on the
        returned frame's ``attrs``.
        """
        if provider is None:
            logger.warning(
                "HistoricalStore: no provider available for live fetch of %s.", symbol
            )
            return pd.DataFrame(columns=_DF_COLUMNS)
        try:
            df = provider.get_intraday_bars(symbol, lookback_days=lookback_days)
            if df is None or df.empty:
                return pd.DataFrame(columns=_DF_COLUMNS)
            source = _attrs_source(df)
            in_attrs = getattr(df, "attrs", None) or {}
            substituted = in_attrs.get(SUBSTITUTED_BARS_ATTR)
            out = self._normalize_shape(df)
            if source:
                out.attrs[_BARS_SOURCE_ATTR] = source
            if substituted:
                out.attrs[SUBSTITUTED_BARS_ATTR] = substituted
            # Provenance the write gate reads (_is_unstorable_fallback).
            for key in (BARS_PRIMARY_ATTR, PRIMARY_SKIP_ATTR):
                if in_attrs.get(key):
                    out.attrs[key] = in_attrs[key]
            return out
        except Exception as exc:
            logger.warning(
                "HistoricalStore: live fetch failed for %s: %s", symbol, exc
            )
            return pd.DataFrame(columns=_DF_COLUMNS)

    def _upsert_bars(self, symbol: str, df: pd.DataFrame, source: str) -> None:
        """INSERT OR REPLACE rows from *df* into price_bars."""
        self._write_bars(symbol, df, source, replace_all=False)

    def _replace_all_bars(self, symbol: str, df: pd.DataFrame, source: str) -> None:
        """Delete every stored row for *symbol* and insert *df*'s rows, in ONE
        transaction (a failure part-way rolls the delete back)."""
        self._write_bars(symbol, df, source, replace_all=True)

    def _final_stored_dates(self, symbol: str, df: pd.DataFrame) -> set:
        """ISO dates of *df*'s unusable rows whose stored row has prices that
        were final when stored: the rows *df* must not overwrite. Empty
        (no query) for a frame with no gap."""
        bad = pd.to_datetime(df.index[~usable_rows(df, strict=True)]).strftime("%Y-%m-%d")
        if not len(bad):
            return set()
        with self._lock:
            rows = self._get_conn().execute(
                "SELECT date, fetched_at FROM price_bars WHERE symbol = ? "
                "AND date >= ? AND date <= ? AND close IS NOT NULL",
                (symbol, bad.min(), bad.max()),
            ).fetchall()
        return {d for d, fetched_at in rows if _bar_was_final(d, fetched_at)} & set(bad)

    def _unconfirmed_dates(self, symbol: str, df: pd.DataFrame) -> set:
        """ISO dates stored mid-session that *df* covers on both sides but
        leaves out: the vendor has no bar for them (or had one with a missing
        price, dropped by its parser), so the mid-session price must not stand
        as that day's close."""
        days = pd.to_datetime(df.index).strftime("%Y-%m-%d")
        with self._lock:
            rows = self._get_conn().execute(
                "SELECT date, fetched_at FROM price_bars WHERE symbol = ? "
                "AND date > ? AND date < ?",
                (symbol, days.min(), days.max()),
            ).fetchall()
        return {d for d, fetched_at in rows if not _bar_was_final(d, fetched_at)} - set(days)

    def _write_bars(
        self, symbol: str, df: pd.DataFrame, source: str, *, replace_all: bool
    ) -> None:
        # The one write path for price_bars: a substituted fallback frame
        # (SUBSTITUTED_BARS_ATTR) is on a different vendor's adjustment scale
        # and must never be stored next to the primary's rows.
        if _is_substituted(df):
            raise ValueError(
                f"refusing to store a substituted bars frame for {symbol} "
                f"({df.attrs.get(SUBSTITUTED_BARS_ATTR)}) in price_bars"
            )
        # Likewise a frame the chain served from a non-primary backend for any
        # reason but "the primary has no data for this symbol" (PR 1b). The
        # read path never gets here with one (it serves it unstored); this is
        # the backstop for any other caller.
        if _is_unstorable_fallback(df):
            raise ValueError(
                f"refusing to store a non-primary bars frame for {symbol} "
                f"(source={_attrs_source(df)!r}, primary="
                f"{df.attrs.get(BARS_PRIMARY_ATTR)!r}, primary_skip="
                f"{df.attrs.get(PRIMARY_SKIP_ATTR)!r}) in price_bars"
            )
        # A bar with a missing price never replaces a final stored one. It does
        # replace a mid-session one, so an 11:00 price cannot become that day's
        # permanent close; one the frame leaves out is deleted for that reason.
        gone: set = set()
        if not replace_all and len(df):
            gone = self._unconfirmed_dates(symbol, df)
            settled = self._final_stored_dates(symbol, df)
            if settled:
                df = df[~pd.to_datetime(df.index).strftime("%Y-%m-%d").isin(settled)]
        # fetched_at comes from the module clock seam (same instant as
        # datetime.now(timezone.utc) in production) so a test pinning
        # _now_et() also pins the stored fetch time the finality check reads.
        now_ts = _bars_fetched_at_iso()
        n = len(df)
        # Column-wise build instead of df.iterrows() (avoids constructing a
        # Series per row). itertuples() isn't a fit here: "Adj Close" isn't a
        # valid Python identifier and some providers omit that
        # column entirely, so per-column optional-missing handling below
        # mirrors the old row.get(...) per-key default of None.
        dates = pd.to_datetime(df.index).strftime("%Y-%m-%d")

        def _num_col(col: str) -> list:
            if col not in df.columns:
                return [None] * n
            return [_float_or_none(v) for v in df[col].to_numpy()]

        def _int_col(col: str) -> list:
            if col not in df.columns:
                return [None] * n
            return [_int_or_none(v) for v in df[col].to_numpy()]

        rows = list(zip(
            [symbol] * n,
            dates,
            _num_col("Open"),
            _num_col("High"),
            _num_col("Low"),
            _num_col("Close"),
            _num_col("Adj Close"),
            _int_col("Volume"),
            [source] * n,
            [now_ts] * n,
        ))
        from db_config import session_scope, get_dbapi_connection
        with self._lock:
            with session_scope(self.Session) as session:
                raw_conn = session.connection().connection
                conn = get_dbapi_connection(raw_conn)
                if replace_all:
                    conn.execute("DELETE FROM price_bars WHERE symbol = ?", (symbol,))
                conn.executemany(
                    "DELETE FROM price_bars WHERE symbol = ? AND date = ?",
                    [(symbol, d) for d in sorted(gone)],
                )
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO price_bars
                        (symbol, date, open, high, low, close, adj_close, volume, source, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        logger.debug(
            "HistoricalStore: %s %d bars for %s.",
            "replaced all rows with" if replace_all else "upserted", len(rows), symbol,
        )

    def _read_from_db(self, symbol: str, lookback_days: int) -> pd.DataFrame:
        """Read the stored rows for *symbol* dated within the trailing
        *lookback_days* CALENDAR days (``_bars_lookback_cutoff``)."""
        cutoff = _bars_lookback_cutoff(lookback_days)
        with self._lock:
            conn = self._get_conn()
            rows = conn.execute(
                f"""
                SELECT date, {_SELECT_COLS}
                FROM price_bars
                WHERE symbol = ? AND date >= ?
                ORDER BY date ASC
                """,  # nosec B608
                (symbol, cutoff),
            ).fetchall()

        if not rows:
            return pd.DataFrame(columns=_DF_COLUMNS)

        dates = [r[0] for r in rows]
        data = {
            "Open":   [r[1] for r in rows],
            "High":   [r[2] for r in rows],
            "Low":    [r[3] for r in rows],
            "Close":  [r[4] for r in rows],
            # r[5] = adj_close (stored but excluded from the public shape)
            "Volume": [r[6] for r in rows],
        }
        idx = pd.DatetimeIndex(dates)
        df = pd.DataFrame(data, index=idx)
        df.index = df.index.tz_localize(None)
        df.index.name = None
        return drop_interior_gaps(df, symbol)

    @staticmethod
    def _normalize_shape(df: pd.DataFrame) -> pd.DataFrame:
        """Standardize a provider DataFrame to the public shape contract."""
        rename = {
            c: c.title()
            for c in df.columns
            if c.lower() in {"open", "high", "low", "close", "volume"}
        }
        df = df.rename(columns=rename)
        if hasattr(df.index, "tz") and df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        return df


# ─────────────────────────────────────────────────────────────────────────────
# Module-level helpers
# ─────────────────────────────────────────────────────────────────────────────

def _float_or_none(v) -> Optional[float]:
    try:
        f = float(v)
        return None if (f != f) else f  # NaN check
    except (TypeError, ValueError):
        return None


def _int_or_none(v) -> Optional[int]:
    try:
        f = float(v)
        if f != f:
            return None  # NaN
        return int(f)
    except (TypeError, ValueError):
        return None


def _insider_quarter_end(year: Any, quarter: Any):
    """Last calendar day of ``(year, quarter)``, or None when it cannot exist
    (quarter outside 1-4, year outside 1-9999)."""
    from datetime import date as _date

    y, q = _int_or_none(year), _int_or_none(quarter)
    if y is None or q is None or not 1 <= q <= 4:
        return None
    month, day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[q]
    try:
        return _date(y, month, day)
    except ValueError:
        return None


def _insider_quarter_start(year: Any, quarter: Any):
    """First calendar day of ``(year, quarter)``, or None when it cannot exist."""
    from datetime import date as _date

    y, q = _int_or_none(year), _int_or_none(quarter)
    if y is None or q is None or not 1 <= q <= 4:
        return None
    try:
        return _date(y, 3 * (q - 1) + 1, 1)
    except ValueError:
        return None


def _insider_junk_reason(year: Any, quarter: Any, today: Any) -> Optional[str]:
    """Why ``(year, quarter)`` can never be a real FMP quarter, else None.

    Junk = year < 1990 (year 0, year 24), quarter outside 1-4, or a quarter
    that STARTS after *today*. A quarter that has started but not ended is
    real (an in-progress quarter FMP already reports) and is never junk; it is
    only withheld from the default READ until it has ended
    (``get_insider_stats``), which the minimum-lag rule would do anyway.
    """
    y, q = _int_or_none(year), _int_or_none(quarter)
    if y is None or y < _INSIDER_MIN_PLAUSIBLE_YEAR:
        return "implausible_year"
    if q is None or not 1 <= q <= 4:
        return "invalid_quarter"
    start = _insider_quarter_start(y, q)
    if start is None:
        return "implausible_year"
    if start > today:
        return "future_quarter"
    return None


def _insider_ratio_or_none(ratio: Any, disposed_transactions: Any) -> Optional[float]:
    """The stored acquired/disposed ratio, or None when it is undefined.

    FMP writes ``0.0`` when there are no dispositions; that is "undefined", not
    "no buying" (CONSTRAINT #4). Only a ratio with ``disposed_transactions > 0``
    is a measurement; a missing disposed count with a non-zero ratio is kept
    (a non-zero value cannot be the undefined-ratio 0.0).
    """
    value = _float_or_none(ratio)
    if value is None:
        return None
    disposed = _int_or_none(disposed_transactions)
    if disposed is None:
        return value if value != 0.0 else None
    return value if disposed > 0 else None


# ── Bars: clock seam, calendar window, NYSE calendar, bar finality ──────────

def _now_et() -> datetime:
    """Current tz-aware wall time in America/New_York.

    The bars store's single clock seam: ``_get_bars_db_path`` derives
    "today", the final-bar cutoff and the stale check from it, and
    ``_bars_fetched_at_iso`` the stored ``fetched_at``. Tests monkeypatch
    ``data.historical_store._now_et`` (returning an ET-aware datetime) to pin
    the clock instead of depending on wall time.
    """
    return datetime.now(_SENTIMENT_ET)


def _bars_fetched_at_iso() -> str:
    """``price_bars.fetched_at`` value: the seam's instant as a UTC ISO string
    (same format as ``datetime.now(timezone.utc).isoformat()``)."""
    return _now_et().astimezone(timezone.utc).isoformat()


def _bars_lookback_cutoff(lookback_days: int) -> str:
    """First date (``YYYY-MM-DD``) of the trailing *lookback_days* CALENDAR-day
    window every ``get_bars`` path serves. ``_read_from_db`` filters on it and
    the live-fetch fallbacks trim to it (``_trim_to_lookback``), because
    providers read ``lookback_days`` as a BAR count and would otherwise return
    ~1.45x the window.

    Counted back from the ET date of the store's clock seam (``_now_et``), the
    date FMPProvider windows its network requests from and
    ``_bar_count_for_calendar_window`` counts sessions to. It used to count
    from the host's naive local date, identical on an ET host and a day later
    than ET on a UTC host from 00:00 to 05:00 UTC, so the stored window and
    the network window of one beta computation started a day apart there."""
    return (
        pd.Timestamp(_now_et().date()) - pd.Timedelta(days=lookback_days)
    ).strftime("%Y-%m-%d")


def _trim_to_lookback(df: pd.DataFrame, lookback_days: int) -> pd.DataFrame:
    """Drop rows dated before ``_bars_lookback_cutoff(lookback_days)``.

    Keeps ``df.attrs``. A frame whose index can't be read as dates is returned
    unchanged (never raises)."""
    if df is None:
        return pd.DataFrame(columns=_DF_COLUMNS)
    if df.empty:
        return df
    try:
        idx = pd.to_datetime(df.index)
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        cutoff = pd.Timestamp(_bars_lookback_cutoff(lookback_days))
        return df.loc[idx >= cutoff]
    except (TypeError, ValueError) as exc:
        logger.debug("_trim_to_lookback: index not date-like (%s); returning untrimmed.", exc)
        return df


def _last_served_day(df: pd.DataFrame) -> pd.Timestamp:
    """The day a non-empty served frame is current through: its last row with a
    close (its last row when none has one)."""
    day = last_close_day(df)
    return day if day is not None else pd.Timestamp(df.index[-1]).normalize()


def _is_substituted(df) -> bool:
    """True when *df* is a substituted fallback frame (``SUBSTITUTED_BARS_ATTR``)."""
    attrs = getattr(df, "attrs", None) or {}
    return bool(isinstance(attrs, dict) and attrs.get(SUBSTITUTED_BARS_ATTR))


def _is_unstorable_fallback(df) -> bool:
    """True when *df* came from a backend other than its chain's primary
    (``attrs[BARS_PRIMARY_ATTR]``) for any reason except one in
    ``STORABLE_PRIMARY_SKIPS``: such a frame is served and never stored in
    ``price_bars`` (PR 1b).

    A frame with no ``BARS_PRIMARY_ATTR`` came from a provider with no chain
    (a bare provider is its own primary) and is storable, as before. A frame
    that names a primary but no matching source, or no skip reason, fails
    closed (unstorable). Never raises.
    """
    try:
        attrs = getattr(df, "attrs", None) or {}
        if not isinstance(attrs, dict):
            return False
        primary = attrs.get(BARS_PRIMARY_ATTR)
        if not primary:
            return False
        if _attrs_source(df) == str(primary):
            return False
        return attrs.get(PRIMARY_SKIP_ATTR) not in STORABLE_PRIMARY_SKIPS
    except Exception as exc:  # noqa: BLE001 - fail closed: unstorable
        logger.debug("_is_unstorable_fallback: unreadable attrs (%s); not storing.", exc)
        return True


def _fallback_cache_clock() -> float:
    """The fallback-frame cache's clock: the bar store's own clock seam
    (``_now_et``) as epoch seconds, so a test that pins the store's clock
    pins the cache's too, and an entry never outlives the wall-clock TTL."""
    return _now_et().timestamp()


def _fallback_cache_entry_fresh(stored_at: float, now: float) -> bool:
    """True while an entry stored at *stored_at* is younger than the TTL. An
    entry from the future (the clock moved back) is not fresh."""
    return 0.0 <= now - stored_at < _FALLBACK_FRAME_CACHE_TTL_SECONDS


def _copy_bars_frame(df: pd.DataFrame) -> pd.DataFrame:
    """A copy of *df* whose ``attrs`` are independent of the original's (a
    caller marking the copy stale must not mark the cached frame)."""
    out = df.copy()
    out.attrs = copy.deepcopy(dict(df.attrs))
    return out


def _entry_age_ok(stored_at: float, now: float, max_age: float) -> bool:
    """True while an entry is younger than *max_age*; never for an entry from
    the future (the clock moved back)."""
    return 0.0 <= now - stored_at < max_age


def _deep_check_key(symbol: str, now_et: datetime) -> tuple:
    return ("deep_scale_check", str(symbol).upper(), now_et.date().isoformat())


def _deep_check_deferred(symbol: str, now_et: datetime) -> bool:
    """True when *symbol*'s one-time deep scale check already ran today and was
    answered by a substituted frame (the primary vendor is frozen): the check
    compared nothing, so it stays unrecorded, but it is not re-fetched on every
    top-up (batch review 14, br005). Keys live in ``_FROZEN_WARNED``, the
    process-wide once-per-ET-day set. Never raises."""
    try:
        with _FROZEN_WARNED_LOCK:
            return _deep_check_key(symbol, now_et) in _FROZEN_WARNED
    except Exception:  # noqa: BLE001 - not deferred: the check runs as before
        return False


def _defer_deep_check(symbol: str, now_et: datetime) -> None:
    try:
        with _FROZEN_WARNED_LOCK:
            _FROZEN_WARNED.add(_deep_check_key(symbol, now_et))
    except Exception:  # noqa: BLE001
        pass


def _fallback_frame_cache_put(symbol: str, lookback_days: int, frame: pd.DataFrame) -> None:
    """Remember an unstored fallback frame served for *symbol*'s trailing
    *lookback_days* window (one entry per symbol: a wider kept frame of the
    same vendor whose last bar is at least as recent is kept instead). Entries
    past ``_FALLBACK_FRAME_REUSE_SECONDS`` are pruned on the way. Never raises."""
    try:
        now = _fallback_cache_clock()
        covers_from = _bars_lookback_cutoff(int(lookback_days))
        stored = _copy_bars_frame(frame)
        stored.attrs.pop(STALE_BARS_ATTR, None)
        sym = str(symbol).upper()
        with _FALLBACK_FRAME_CACHE_LOCK:
            for key in [
                k for k, (ts, _cf, _df) in _FALLBACK_FRAME_CACHE.items()
                if not _entry_age_ok(ts, now, _FALLBACK_FRAME_REUSE_SECONDS)
            ]:
                _FALLBACK_FRAME_CACHE.pop(key, None)
            old = _FALLBACK_FRAME_CACHE.get(sym)
            if (
                old is not None and _fallback_cache_entry_fresh(old[0], now)
                and old[1] < covers_from and not old[2].empty and not stored.empty
                and _attrs_source(old[2]) == _attrs_source(stored)
                and old[2].index[-1] >= stored.index[-1]
            ):
                return
            _FALLBACK_FRAME_CACHE[sym] = (now, covers_from, stored)
    except Exception as exc:  # noqa: BLE001 - a cache miss next time is harmless
        logger.debug("_fallback_frame_cache_put(%s) failed: %s", symbol, exc)


def _fallback_frame_cache_lookup(
    symbol: str, lookback_days: int, max_age: float
) -> Optional[Tuple[float, pd.DataFrame]]:
    """``(epoch seconds stored, trimmed copy)`` of *symbol*'s kept fallback
    frame when it is younger than *max_age* and covers the trailing
    *lookback_days* window, else None. Never raises (a failure reads as a
    miss)."""
    sym = str(symbol).upper()
    try:
        with _FALLBACK_FRAME_CACHE_LOCK:
            entry = _FALLBACK_FRAME_CACHE.get(sym)
            if entry is None:
                return None
            ts, covers_from, frame = entry
            if not _entry_age_ok(ts, _fallback_cache_clock(), max_age):
                if max_age >= _FALLBACK_FRAME_REUSE_SECONDS:
                    _FALLBACK_FRAME_CACHE.pop(sym, None)
                return None
            if covers_from > _bars_lookback_cutoff(int(lookback_days)):
                return None  # kept for a narrower window than this caller's
            out = _copy_bars_frame(frame)
        return ts, _trim_to_lookback(out, lookback_days)
    except Exception as exc:  # noqa: BLE001 - a miss: the store fetches as usual
        logger.debug("_fallback_frame_cache_lookup(%s) failed: %s", symbol, exc)
        return None


def _fallback_frame_cache_get(symbol: str, lookback_days: int) -> Optional[pd.DataFrame]:
    """A copy of *symbol*'s cached fallback frame, trimmed to the trailing
    *lookback_days* window, while it is younger than
    ``_FALLBACK_FRAME_CACHE_TTL_SECONDS`` and was fetched for a window at least
    that wide, else None. Never raises."""
    hit = _fallback_frame_cache_lookup(symbol, lookback_days, _FALLBACK_FRAME_CACHE_TTL_SECONDS)
    return None if hit is None else hit[1]


def _fallback_frame_cache_reusable(
    symbol: str, lookback_days: int
) -> Optional[Tuple[float, pd.DataFrame]]:
    """Like :func:`_fallback_frame_cache_get` but up to
    ``_FALLBACK_FRAME_REUSE_SECONDS`` old, and with the epoch seconds it was
    stored: a frame to splice a same-vendor top-up onto
    (:func:`_splice_same_vendor_tail`), never served as is."""
    return _fallback_frame_cache_lookup(symbol, lookback_days, _FALLBACK_FRAME_REUSE_SECONDS)


def _closes_agree(a: pd.DataFrame, b: pd.DataFrame) -> Optional[bool]:
    """On the dates *a* and *b* share: True when every Close agrees within the
    adjustment-drift tolerance, False on a breach, None when they share no
    date with a usable Close (nothing to compare)."""
    try:
        ca = pd.to_numeric(a["Close"], errors="coerce")
        cb = pd.to_numeric(b["Close"], errors="coerce")
        ca.index = pd.DatetimeIndex(ca.index).normalize()
        cb.index = pd.DatetimeIndex(cb.index).normalize()
        ca = ca[~ca.index.duplicated(keep="last")]
        cb = cb[~cb.index.duplicated(keep="last")]
        common = ca.index.intersection(cb.index)
        if common.empty:
            return None
        x, y = ca.loc[common], cb.loc[common]
        ok = x.notna() & y.notna() & (x.abs() >= 1e-12)
        x, y = x[ok], y[ok]
        if x.empty:
            return None
        abs_gap = (y - x).abs()
        rel_gap = abs_gap / x.abs()
        breach = (rel_gap > _ADJUSTMENT_DRIFT_TOLERANCE) & (abs_gap > _ADJUSTMENT_DRIFT_ABS_FLOOR)
        return not bool(breach.any())
    except Exception:  # noqa: BLE001 - unknown: treated as a disagreement
        return False


def _first_unsettled_bar_date(stored_at: float) -> pd.Timestamp:
    """The first bar date that was NOT final at epoch *stored_at*: the stored
    ET date itself, or the next date once past ``_BAR_FINAL_CUTOFF_ET``."""
    stored_et = datetime.fromtimestamp(float(stored_at), tz=_SENTIMENT_ET)
    day = pd.Timestamp(stored_et.date())
    return day + pd.Timedelta(days=1) if _past_bar_final_cutoff(stored_et) else day


def _splice_same_vendor_tail(
    kept: pd.DataFrame, tail: pd.DataFrame, kept_stored_at: Optional[float] = None
) -> Optional[pd.DataFrame]:
    """*kept* (an earlier fallback frame) with *tail* (a fresh small top-up)
    spliced on, when both come from the SAME vendor and agree on every common
    date within the drift tolerance; the tail's rows win on the common dates
    (``join_bars``: one with a missing price does not hide a kept one) and the result carries the tail's ``attrs``. None otherwise (no overlap, a
    mismatch such as a dividend re-adjustment, another vendor): the caller then
    re-requests the whole window. Never raises.

    *kept_stored_at* (epoch seconds the kept frame was stored): its rows dated
    on or after the first bar date that was not final then
    (:func:`_first_unsettled_bar_date`, e.g. today's bar kept at 10:00 ET)
    were in progress, so they are left out of the agreement check and
    dropped; the tail's rows serve those dates."""
    try:
        if kept is None or tail is None or kept.empty or tail.empty:
            return None
        if _attrs_source(kept) is None or _attrs_source(kept) != _attrs_source(tail):
            return None
        if kept_stored_at is not None:
            unsettled_from = _first_unsettled_bar_date(kept_stored_at)
            kept = kept[pd.DatetimeIndex(kept.index).normalize() < unsettled_from]
            if kept.empty:
                return None
        if _closes_agree(kept, tail) is not True:
            return None
        k = kept.copy()
        k.index = pd.DatetimeIndex(k.index)
        t = tail.copy()
        t.index = pd.DatetimeIndex(t.index)
        out = join_bars(k, t)
        out.attrs = copy.deepcopy(dict(tail.attrs))
        return out
    except Exception as exc:  # noqa: BLE001 - re-request instead
        logger.debug("_splice_same_vendor_tail failed: %s", exc)
        return None


def _bar_count_for_calendar_window(lookback_days: int) -> int:
    """The BAR count a provider needs to cover the trailing *lookback_days*
    CALENDAR days: the NYSE sessions in that window plus 2. Providers read
    their ``lookback_days`` argument as a bar count (FMP then asks
    ``ceil(bars * 1.45)`` calendar days), so passing calendar days asked
    ~1.45x the window (FMP PR 4). Falls back to *lookback_days* (the old,
    wider request) if the calendar cannot be read. Never raises."""
    try:
        days = int(lookback_days)
        today = pd.Timestamp(_now_et().date())
        start = pd.Timestamp(_bars_lookback_cutoff(days))
        return max(1, int(len(_nyse_sessions(start, today))) + 2)
    except Exception as exc:  # noqa: BLE001 - the old (wider) request
        logger.debug("_bar_count_for_calendar_window(%s) failed: %s", lookback_days, exc)
        try:
            return max(1, int(lookback_days))
        except (TypeError, ValueError):
            return 1


def _readonly_cache_put(symbol: str, db_last_bar: Optional[pd.Timestamp], kind: str,
                        frame: pd.DataFrame, covers_from: Optional[str]) -> None:
    """Remember what a readonly store fetched for *symbol* (one entry per
    symbol). Expired entries are pruned on the way. Never raises."""
    try:
        now = _fallback_cache_clock()
        last = pd.Timestamp(db_last_bar).strftime("%Y-%m-%d") if db_last_bar is not None else None
        stored = _copy_bars_frame(frame)
        stored.attrs.pop(STALE_BARS_ATTR, None)
        with _READONLY_TAIL_CACHE_LOCK:
            for key in [
                k for k, entry in _READONLY_TAIL_CACHE.items()
                if not _fallback_cache_entry_fresh(entry[0], now)
            ]:
                _READONLY_TAIL_CACHE.pop(key, None)
            _READONLY_TAIL_CACHE[str(symbol).upper()] = (now, last, kind, stored, covers_from)
    except Exception as exc:  # noqa: BLE001 - a miss next time is harmless
        logger.debug("_readonly_cache_put(%s) failed: %s", symbol, exc)


def _in_progress_bar_now_final(stored_at: float, frame: pd.DataFrame, now: float) -> bool:
    """True when *frame*, stored at epoch *stored_at*, holds a bar that was
    still in progress then (dated on or after
    :func:`_first_unsettled_bar_date`) and that bar's day is past its final
    cutoff at *now*: the entry must not outlive the cutoff (a 15:45 ET tail
    would otherwise serve its mid-session close until 16:40, unmarked). Never
    raises; an unreadable entry counts as True (refetched)."""
    try:
        if frame is None or frame.empty:
            return False
        unsettled_from = _first_unsettled_bar_date(stored_at)
        last_bar = pd.Timestamp(pd.DatetimeIndex(frame.index)[-1]).normalize()
        if last_bar < unsettled_from:
            return False
        now_et = datetime.fromtimestamp(float(now), tz=_SENTIMENT_ET)
        now_day = pd.Timestamp(now_et.date())
        return now_day > last_bar or (now_day == last_bar and _past_bar_final_cutoff(now_et))
    except Exception as exc:  # noqa: BLE001 - a miss: refetched
        logger.debug("_in_progress_bar_now_final failed: %s", exc)
        return True


def _readonly_cache_get(
    symbol: str, lookback_days: int, db_last_bar: Optional[pd.Timestamp]
) -> Optional[Tuple[str, pd.DataFrame]]:
    """``(kind, frame copy)`` for *symbol* while the entry is fresh, the DB's
    last stored bar is the one it was fetched against, and (kind ``whole``) it
    covers the trailing *lookback_days* window. Else None. Never raises."""
    sym = str(symbol).upper()
    try:
        last = pd.Timestamp(db_last_bar).strftime("%Y-%m-%d") if db_last_bar is not None else None
        with _READONLY_TAIL_CACHE_LOCK:
            entry = _READONLY_TAIL_CACHE.get(sym)
            if entry is None:
                return None
            ts, entry_last, kind, frame, covers_from = entry
            now = _fallback_cache_clock()
            if (
                not _fallback_cache_entry_fresh(ts, now) or entry_last != last
                or _in_progress_bar_now_final(ts, frame, now)
            ):
                _READONLY_TAIL_CACHE.pop(sym, None)
                return None
            if kind == "whole" and (covers_from is None
                                    or covers_from > _bars_lookback_cutoff(int(lookback_days))):
                return None
            return kind, _copy_bars_frame(frame)
    except Exception as exc:  # noqa: BLE001 - a miss
        logger.debug("_readonly_cache_get(%s) failed: %s", symbol, exc)
        return None


def _attrs_source(df) -> Optional[str]:
    """The bars backend label a provider stamped on ``df.attrs["source"]``."""
    attrs = getattr(df, "attrs", None) or {}
    value = attrs.get(_BARS_SOURCE_ATTR) if isinstance(attrs, dict) else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _bars_source_label(df, provider) -> str:
    """``price_bars.source`` for rows from *df*: the backend that actually
    served them (``df.attrs["source"]``), else the old label -- the
    provider's ``source_name`` (for ``CompositeProvider`` that names the
    FUNDAMENTALS provider, which is why the attr exists)."""
    return _attrs_source(df) or getattr(provider, "source_name", "yfinance")


_NYSE_CALENDAR_FALLBACK_WARNED = False


@functools.lru_cache(maxsize=16)
def _market_holidays(first_year: int, last_year: int) -> pd.DatetimeIndex:
    """Full-day NYSE closures in ``[first_year, last_year]``.

    ``holidays.NYSE()`` -- the calendar ``shared/market_hours.py`` uses (open
    on Columbus Day and Veterans Day, closed on Good Friday). Only when that
    package can't be imported does this fall back to pandas'
    ``USFederalHolidayCalendar`` (wrong on exactly those three days), logging
    a WARNING once per process.
    """
    global _NYSE_CALENDAR_FALLBACK_WARNED
    try:
        import holidays as _holidays_pkg

        closures = _holidays_pkg.NYSE(years=range(first_year, last_year + 1))
        return pd.DatetimeIndex(pd.to_datetime(list(closures.keys())))
    except Exception as exc:  # noqa: BLE001 - any import/construct failure -> fallback
        if not _NYSE_CALENDAR_FALLBACK_WARNED:
            _NYSE_CALENDAR_FALLBACK_WARNED = True
            logger.warning(
                "HistoricalStore: NYSE holiday calendar (holidays.NYSE) unavailable "
                "(%s); falling back to pandas' USFederalHolidayCalendar, which "
                "treats Columbus Day/Veterans Day as closed and misses Good Friday.",
                exc,
            )
        from pandas.tseries.holiday import USFederalHolidayCalendar

        return USFederalHolidayCalendar().holidays(
            start=f"{first_year}-01-01", end=f"{last_year}-12-31"
        )


# ``_nyse_sessions`` memo (efficiency review 2026-11, E5): every symbol's
# ``get_bars`` asks for the same ``(max_date, today)`` span, two or three times,
# and each answer was a fresh ``bdate_range`` + holiday ``isin``. Key: the
# normalized ``(start, end)``. Each entry also keeps the holiday index it was
# built from, and a hit is served only while ``_market_holidays`` still returns
# that very object, so clearing or rebuilding the calendar (the
# ``holidays``-package fallback tests do) can never serve sessions computed from
# another calendar. Values are immutable ``DatetimeIndex`` objects, safe to share
# across threads. Bounded: cleared when full (the working set is a few spans).
_SESSIONS_CACHE: Dict[Tuple[pd.Timestamp, pd.Timestamp], Tuple[int, int, pd.DatetimeIndex, pd.DatetimeIndex]] = {}
_SESSIONS_CACHE_LOCK = threading.Lock()
_SESSIONS_CACHE_MAX = 512


def reset_nyse_sessions_cache() -> None:
    """Empty the ``_nyse_sessions`` memo (tests)."""
    with _SESSIONS_CACHE_LOCK:
        _SESSIONS_CACHE.clear()


def _nyse_sessions(start, end) -> pd.DatetimeIndex:
    """NYSE session dates (tz-naive midnight) in ``[start, end]``."""
    key = (pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize())
    with _SESSIONS_CACHE_LOCK:
        hit = _SESSIONS_CACHE.get(key)
    if hit is not None:
        first_year, last_year, closed_then, sessions = hit
        if _market_holidays(first_year, last_year) is closed_then:
            return sessions
    days = pd.bdate_range(start=key[0], end=key[1])
    if len(days) == 0:
        return days
    first_year, last_year = int(days[0].year), int(days[-1].year)
    closed = _market_holidays(first_year, last_year)
    sessions = days[~days.isin(closed)]
    with _SESSIONS_CACHE_LOCK:
        if len(_SESSIONS_CACHE) >= _SESSIONS_CACHE_MAX:
            _SESSIONS_CACHE.clear()
        _SESSIONS_CACHE[key] = (first_year, last_year, closed, sessions)
    return sessions


def _is_nyse_session(day) -> bool:
    try:
        return len(_nyse_sessions(day, day)) == 1
    except Exception as exc:  # noqa: BLE001 - degrade to "any weekday"
        logger.debug("_is_nyse_session(%s) failed: %s", day, exc)
        return pd.Timestamp(day).dayofweek < 5


def _elapsed_nyse_sessions(max_date: pd.Timestamp, today: pd.Timestamp) -> int:
    """NYSE sessions in ``(max_date, today]``."""
    try:
        sessions = _nyse_sessions(max_date, today)
        return int((sessions > pd.Timestamp(max_date).normalize()).sum())
    except Exception as exc:  # noqa: BLE001 - never block a top-up on a calendar error
        logger.warning(
            "Failed to compute NYSE trading days (%s). Falling back to calendar days.", exc
        )
        return (today - max_date).days


def _past_bar_final_cutoff(moment_et: datetime) -> bool:
    """True when the ET wall time *moment_et* is at/after ``_BAR_FINAL_CUTOFF_ET``."""
    return (moment_et.hour, moment_et.minute) >= _BAR_FINAL_CUTOFF_ET


def _completed_sessions_after(last_bar: pd.Timestamp, now_et: datetime) -> int:
    """NYSE sessions after *last_bar* whose bar should be FINAL by *now_et*:
    every session before today, plus today once past the final cutoff."""
    today = pd.Timestamp(now_et.date())
    last = pd.Timestamp(last_bar).normalize()
    if last >= today:
        return 0
    try:
        sessions = _nyse_sessions(last, today)
    except Exception as exc:  # noqa: BLE001 - degrade to weekdays
        logger.debug("_completed_sessions_after: calendar failed (%s); using weekdays.", exc)
        sessions = pd.bdate_range(start=last, end=today)
    sessions = sessions[sessions > last]
    if not _past_bar_final_cutoff(now_et):
        sessions = sessions[sessions < today]
    return int(len(sessions))


def _bar_was_final(bar_date, fetched_at) -> bool:
    """Was a stored daily bar FINAL when it was stored?

    True when it was fetched on a later ET date than its own, or on its own
    date at/after the final cutoff. False when it was fetched on its own date
    before the cutoff (it may have been the in-progress intraday bar), before
    its own date, or when ``fetched_at`` is unreadable (treated as possibly
    partial). ``fetched_at`` is the stored UTC ISO string; a naive value is
    read as UTC.
    """
    try:
        fetched = datetime.fromisoformat(str(fetched_at))
        bar_day = pd.Timestamp(bar_date).date()
    except (TypeError, ValueError):
        return False
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=timezone.utc)
    fetched_et = fetched.astimezone(_SENTIMENT_ET)
    if fetched_et.date() != bar_day:
        return fetched_et.date() > bar_day
    return _past_bar_final_cutoff(fetched_et)


def _fundamentals_payload_is_empty(raw: Any) -> bool:
    """True for an empty provider response AND for a non-empty one that holds
    numeric field but no finite one (an outage's all-NaN shell: shortName,
    sector 'N/A', NaN metrics). Neither is data, so neither is upserted (audit w336). The
    test is ``data.market_data.fundamentals_payload_is_all_nan``,
    imported lazily (this module must not import market_data at load time);
    if that import fails, only a truly empty dict counts as empty."""
    if not raw:
        return True
    try:
        from data.market_data import fundamentals_payload_is_all_nan
    except Exception:  # noqa: BLE001 - fall back to the plain emptiness test
        return False
    return fundamentals_payload_is_all_nan(raw)


def _raw_to_typed_fundamentals(raw: Dict[str, Any]) -> Dict[str, float]:
    """Map a yfinance-style raw fundamentals dict to typed column names.

    Missing keys → ``NaN``, NEVER ``0.0`` (CONSTRAINT #4).
    ``debtToEquity`` is divided by 100 to convert yfinance's percentage
    representation (e.g. 150.0 → 1.5) to a decimal ratio, matching the
    convention in ``processing_engine.calculate_fundamental_metrics``.
    """
    typed: Dict[str, float] = {}
    for raw_key, col in _FUND_KEY_MAP.items():
        val = raw.get(raw_key)
        if val is None:
            typed[col] = float("nan")
        else:
            try:
                f = float(val)
                if col == "debt_to_equity":
                    # yfinance returns D/E as percent (e.g. 150 = 150%); normalise to decimal.
                    f = f / 100.0
                typed[col] = f
            except (TypeError, ValueError):
                typed[col] = float("nan")
    # Ensure all expected keys are present even if the raw dict is sparse.
    for col in _FUND_DB_COLS:
        typed.setdefault(col, float("nan"))
    return typed


def _source_name(provider, raw: Optional[Dict[str, Any]] = None) -> str:
    """Return a human-readable source label for a fundamentals fetch.

    Prefers a PER-SYMBOL ``"_source"`` key embedded in the provider's own
    response dict, falling back to the provider OBJECT's label
    (``provider.source_name``, else its lowercased class name) when the key is
    absent — which is exactly today's behavior, so passing ``raw=None`` or a
    dict without the key is byte-identical to before.

    Why the raw dict wins: once a composite provider can fall back between
    backends per symbol, the provider object's own label describes the CHAIN,
    not the backend that actually served this particular response. Stamping
    the chain's name on a fallback row makes ``fundamentals_history.source``
    silently claim a provenance that isn't true — and that column is the
    ground-truth operator query for "did the chain fall back on me?"
    (``SELECT source, COUNT(*) FROM fundamentals_history
    WHERE as_of = DATE('now') GROUP BY 1``). A per-response key is also
    thread-safe by construction (no shared mutable state), which matters
    because ``data_engine.py`` calls this path under an 8-thread pool.
    """
    if isinstance(raw, dict):
        embedded = raw.get("_source")
        if embedded:
            return str(embedded)
    return getattr(provider, "source_name", type(provider).__name__.lower())


def _main(argv: Optional[List[str]] = None) -> int:
    """Maintenance entry: ``python -m data.historical_store prune-insider-junk``.

    Dry-run unless ``--apply`` is given; prints the report as JSON. The dry
    run opens the DB normally, so it also creates the version table and the
    ``cik`` column if missing (the daemon would do the same on its next start).
    """
    import argparse

    parser = argparse.ArgumentParser(prog="python -m data.historical_store")
    sub = parser.add_subparsers(dest="command", required=True)
    prune = sub.add_parser(
        "prune-insider-junk",
        help="delete junk insider_stats rows (year 0/24, bad quarter, future-dated); "
             "never the fmp-no-data cadence sentinels",
    )
    mode = prune.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (the default)")
    mode.add_argument("--apply", action="store_true", help="actually delete (idempotent)")
    prune.add_argument("--db-path", default=None, help="DB file (default: the live store)")
    args = parser.parse_args(argv)

    store = HistoricalStore(db_path=args.db_path)
    report = store.prune_insider_junk(dry_run=not args.apply)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if "error" in report else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI wrapper
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(_main())
