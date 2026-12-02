"""
scripts/lab_backtest.py
=======================
Runs a paper lab study's pre-registered backtest (phase 1 of the paper lab)
and prints its read. Six studies are built: L1 (risk-managed vs raw
momentum, monthly), L3 (a sector-neutral quality composite vs the
Multifactor rule, quarterly), L5 and L6 (short-term reversal and low
volatility, each against the shared equal-weight control), L7 (post-earnings
drift, top surprises vs all reporters) and L8 (sector-neutral earnings yield
vs the shared equal-weight control). Steps 1 to 7 below are L1's; L3's differences
are listed after them.

What it does, in order
----------------------
1. **Candidates.** Every symbol ``price_bars`` holds today (read-only), or the
   symbols in ``--candidates-file``, minus the reviewed ETF list
   ``docs/experiments/lab_universe_exclude.txt``. SPY is always fetched as
   the trading calendar and the crash filter's market series.
2. **Bars.** Two FMP daily series per symbol, ``--start`` to ``--end``:
   * ``dividend-adjusted`` closes, for returns (so dividends count), and
   * ``non-split-adjusted`` closes and volumes, for the universe rule only.
   Why two: split-adjusted prices for old dates are far below what traded
   (Apple's 2005 close is about $1.30 after its later splits, though it
   traded near $40), so the rule's $5 price floor would wrongly drop large
   companies before their splits. The rule needs the price as traded.
   ``--bars-cache`` saves both to one pickle so a re-run does not refetch.
3. **VIX.** FRED ``VIXCLS`` from the local ``macro_history`` table, read-only.
4. **Universe.** The phase 0 rule (``scripts/build_lab_universe.py``,
   rule version 1) rebuilt at every month end, point in time.
5. **Books.** ``validation/lab_books.py::build_l1_books``: raw, managed, the
   shared random control, and the exploratory band-only book, all net of
   ``TieredCostModel`` costs, $5,000 per arm.
6. **Read.** Primary metric d_t = managed minus raw, net daily, from the
   managed arm's first fill (after its 6-month volatility warm-up); a
   one-sided moving-block bootstrap (20-day blocks, 10,000 draws, seed
   20261125) of its mean (``validation/lab_stats.py``). Also the 2015 to
   2026 sub-period on its own (the survivorship check in lab_README.md rule
   1), the measured correlation of the arms, and the smallest Sharpe gain
   this backtest could detect at that correlation.
7. **Gate.** Each arm through ``validation.harness.StrategyValidationHarness``
   (PBO < 0.5, DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%) with
   ``record_to_history_db=False`` and its own reports folder, so lab runs
   never enter the operator's validation history or the main family-wise
   statistics. The books are already net of per-trade costs, so the
   harness's flat turnover charge is set to 0 to avoid charging twice.

What it never does
------------------
No orders, no paper sleeves, no Pilot changes, no writes to the trading
database (both database reads open it with SQLite ``mode=ro``). It writes a
file only with ``--freeze``, which saves the read as
``OUTPUT_DIR/lab_studies/<study>_backtest.json`` and refuses if that file
already exists: a study's first read is frozen (lab_README.md, "Each read is
frozen when first run"). Without ``--freeze`` it is a dry run that prints.

Study L3 (``--study l3``)
-------------------------
Same candidates, bars, universe rule, costs, read and gate, with these
differences (``docs/experiments/l3_quality.md``; the quality math is in
``validation/lab_quality.py``):

* Quarterly: signal at the last session of March, June, September and
  December, fill at the next session. Data from 2009 (``--start``), so the
  comparison can start in 2010 when the EDGAR facts do.
* Inputs: SEC EDGAR XBRL company facts for every name that is ever in the
  universe (``data/sneqr_quality_facts.py``, throttled to SEC's rate limit;
  ``--facts-cache`` saves them), the point-in-time ``fundamentals_history``
  rows (read-only), and the sector snapshot
  ``forecasting/data/ticker_sectors.csv``.
* Primary metric d_t = quality minus multifactor; the shared random control
  is exploratory.
* ``--coverage-only`` prints each input's coverage by year and stops,
  before any return is computed. The study file asks for that table as a
  dated note before the backtest result is read, so run this first.

Studies L5 and L6 (``--study l5`` / ``--study l6``)
---------------------------------------------------
Prices only (``validation/lab_price_books.py``), same candidates, bars,
monthly universe, costs, read and gate as L1. The control is the shared
equal-weight arm ``lab/control/equal_weight`` (every universe member, monthly),
which L8 and L9 will reuse; the shared random control is exploratory.

* L5 (``docs/experiments/l5_short_term_reversal.md``): ``losers``, each week
  the bottom 10% (at least 50 names) of the latest universe by 5-session
  return, signal at the week's last close, whole book replaced.
* L6 (``docs/experiments/l6_low_volatility.md``): ``low_vol``, monthly, the
  lowest 20% by 252-session volatility of daily log returns (at least 200
  returns) enters, a held name stays while in the lowest 40%.
* ``--coverage-only`` prints each arm's membership counts and name turnover
  and stops, before any return is computed (the plan's no-peeking rule).

Studies L7 and L8 (``--study l7`` / ``--study l8``)
---------------------------------------------------
Coverage first (``--coverage-only``, lab plan PR 2), then the read (lab plan
PR 4; how each rule is read is in the study files' dated notes of
2026-11-30):

* L7 read: ``validation/lab_events.py::l7_schedules``. Every usable event of
  a universe name (a member of the latest monthly rebuild on or before its
  date) with a close on the session before it is bought at the close of the
  first session after its date and held 60 sessions (all_reporters);
  top_surprise keeps only s > 0 at or above the 80th percentile of the
  surprises of the 63 sessions up to and including the event's own. Both
  equal weight, trading only when the set changes. d_t from the registered
  2005-01-01 start. The arms are gated; the random and equal-weight controls
  are exploratory (and give guard B's e_t).
* L8 read: ``validation/lab_value.py::build_l8_books``. Quarterly, within
  each sector peer group enter the top 20% by E/P, exit below the top 40%
  (rounded, at least one), equal weight, against the shared monthly
  ``lab/control/equal_weight``; both are gated. The share-class screen needs
  FMP daily market values (``--mcap-cache``): a name whose share-count market
  value is not within a factor of 1.25 of FMP's, or has no FMP value within
  7 days, is not ranked.

* L7 (``docs/experiments/l7_earnings_drift.md``, ``validation/lab_events.py``):
  FMP ``/earnings`` rows for every name ever in the monthly universe, read
  through ``data/fmp_feeds_company.py::fetch_earnings_rows`` (the shared FMP
  client and its rate limiter) into an operator-owned pickle,
  ``--events-cache``. It never reads or writes the ``earnings_events`` table.
  Prints the usable-event coverage by year, every drop by reason and year,
  the split check, and the backtest start the 80% rule gives (not before
  2005; fewer than 8 years means no paper trading). Data starts in 2004 so
  the universe exists for all of 2005.
* L8 (``docs/experiments/l8_value.md``, ``validation/lab_value.py``): EDGAR
  company facts (trimmed to net income and share counts, fetched through
  ``data/edgar_fundamentals.py``'s SEC throttle; ``--facts-cache``, its own
  cache kind, never L3's file) for every name ever in the quarterly
  universe. Prints E/P coverage by year and by sector, and the multi-class
  and IFRS-without-dei filers that are not ranked.

Study L9 (``--study l9``)
-------------------------
The luck benchmark (``docs/experiments/l9_random_lottery.md``,
``validation/lab_lottery.py``): the 20 registered random strategies, each
long only, equal weight, whole book replaced every H sessions, against the
shared ``lab/control/equal_weight`` arm (e_t). Same candidates, bars,
monthly universe and costs as L5. It reports each strategy's summary over
the full window and the null distribution (median and 90th percentile of
each statistic, and the gate-pass count from a gate run on each window's own
days) over the full window, 2015 on and each frozen real group's window.
No L9 strategy is ever a sleeve or a paper arm. ``--coverage-only`` prints
each strategy's membership counts and name turnover and computes no return. A random strategy failing the gate is
the expected result, so the exit code is 2 only for a short universe.

It prints no "adopt" or "drop" verdict. The study's decision rule needs the
12-month paper read too; this prints the backtest half (gate and d_t) and
the study file gets a dated note.

Gate (lab_README.md rule 4, with the 2026-11-27 relative drawdown leg)
---------------------------------------------------------------------
``lab_gate_verdict`` reads each arm's harness summary: DSR > 0.95, net Sharpe
> 0.5 and a drawdown leg that passes if the harness's max drawdown is below
30% OR the arm's max drawdown over its window is no more than 15 points
deeper than SPY's on the same days (a long-only stock book that only lived
through 2008 is not failed for it). ``harness_deployable`` keeps the plain
harness verdict. Without SPY returns only the absolute leg counts.

"control" in a read (lab_README.md, 2026-11-27 "six places" note, item 5)
--------------------------------------------------------------------------
The word names two different arms, and the keys stay as they are so every
frozen read keeps one format:

* ``books["control"]``, ``gate["control"]`` and the exploratory
  ``*_vs_control`` comparisons are the shared random control,
  ``lab/control/random`` (a sanity floor, never the primary comparison).
* ``labels["control"]`` (and ``control_sleeve_id`` where present) is the
  study's **primary** control, the arm d_t is read against: ``raw`` (L1),
  ``multifactor`` (L3), ``all_reporters`` (L7), or ``equal_weight``
  (``lab/control/equal_weight``, for L5, L6 and L8). ``primary_read`` is d_t.
* Inside any ``compare()`` result, ``sharpe_control`` and
  ``max_drawdown_control`` describe that comparison's second arm.

Usage
-----
    # Dry run: fetch, build, print. Needs FMP_API_KEY and the local DB.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl

    # Freeze the read once you are happy the run is clean.
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl --freeze

    # L3: coverage first (no returns), then the read.
    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl --coverage-only
    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl

Exit codes: 0 done, 1 error, 2 a gate or data-coverage problem worth a look
(an arm failed the gate, or a rebalance had a universe short of 500).
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
import sys
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.build_lab_universe import (  # noqa: E402
    DEFAULT_EXCLUDE_FILE,
    UniverseRule,
    connect_readonly,
    default_db_path,
    read_exclusions,
)
from validation import lab_books, lab_events, lab_price_books, lab_quality, lab_stats, lab_value  # noqa: E402
from validation import lab_lottery  # noqa: E402
from scripts import lab_guards  # noqa: E402

logger = logging.getLogger("lab_backtest")

STUDIES = ("l1", "l3", "l5", "l6", "l7", "l8")
STUDY_FILES = {"l1": "l1_momentum", "l3": "l3_quality", "l5": "l5_short_term_reversal",
               "l6": "l6_low_volatility", "l7": "l7_earnings_drift", "l8": "l8_value"}
#: Where each study's data starts (the first year is warm-up).
DEFAULT_STARTS = {"l1": "2005-01-01", "l3": "2009-01-01", "l5": "2005-01-01", "l6": "2005-01-01",
                  "l7": "2004-01-01", "l8": "2009-01-01"}
#: Studies with a ``--coverage-only`` pass (no returns computed).
COVERAGE_STUDIES = ("l3", "l5", "l6", "l7", "l8")
#: Studies whose return books are not built yet: only ``--coverage-only`` runs.
#: Empty since lab plan PR 4 built L7's and L8's books.
COVERAGE_ONLY_STUDIES: Tuple[str, ...] = ()
#: L7's backtest start, fixed by its coverage pass (l7_earnings_drift.md, dated
#: note of 2026-11-27: "the backtest start is fixed by the 80% rule: 2005-01-01").
L7_STUDY_START = lab_events.L7BookParams().study_start
#: L8's comparison starts at its first fill on or after this day (l8_value.md).
L8_STUDY_START = lab_value.L8Params().study_start
# --- L9 (the random-strategy lottery): registered separately so the other
# studies' entries above stay untouched. A benchmark only: no L9 strategy is
# ever a sleeve or a paper arm.
STUDIES += ("l9",)
STUDY_FILES["l9"] = "l9_random_lottery"
DEFAULT_STARTS["l9"] = "2005-01-01"
COVERAGE_STUDIES += ("l9",)
#: The groups whose frozen read windows L9's distribution is recomputed over
#: (L1 to L8, lab_README.md guard B). Only each read's window dates are read.
LOTTERY_GROUP_FILES = ("l1_momentum", "l2_ml_ranker", "l3_quality", "l4_etf_trend",
                       "l5_short_term_reversal", "l6_low_volatility", "l7_earnings_drift", "l8_value")
# --- end L9
#: Price-only studies (``validation/lab_price_books.py``): treatment arm name.
PRICE_STUDIES = {"l5": "losers", "l6": "low_vol"}
DEFAULT_START = DEFAULT_STARTS["l1"]
#: L3's comparison starts no earlier than this: EDGAR XBRL facts are
#: unreliable before it (``data/sneqr_quality_facts.py::SNEQR_BACKTEST_START``).
L3_STUDY_START = "2010-01-01"
#: The survivorship check's sub-period (lab_README.md rule 1).
SUBPERIOD_START = "2015-01-01"
CALENDAR_SYMBOL = "SPY"
RETURNS_VARIANT = "dividend-adjusted"
UNIVERSE_VARIANT = "non-split-adjusted"
SLEEVE_CASH = 5_000.0
#: Bars a fetcher returns: one OHLCV frame per symbol.
BarsFetcher = Callable[[List[str], str, str, str], Dict[str, pd.DataFrame]]
#: EDGAR ratio rows for one symbol, indexed by SEC filed date.
FactsFetcher = Callable[[str], pd.DataFrame]
#: One symbol's FMP ``/earnings`` rows; ``None`` when the fetch failed.
EventsFetcher = Callable[[str], Optional[List[Dict[str, Any]]]]
#: One symbol's trimmed EDGAR company facts (``{}`` when EDGAR has none;
#: ``None`` when the fetch failed).
ValueFactsFetcher = Callable[[str], Optional[Dict[str, Any]]]
#: One symbol's FMP market value rows; ``None`` when the fetch failed.
MarketCapFetcher = Callable[[str, str, str], Optional[List[Dict[str, Any]]]]
#: Exit code of a ``--freeze`` that was refused because a member's vendor
#: fetch failed (operator decision 4(a), 2026-11-30): nothing is written, no
#: return is computed, and the scheduler retries on its next pass.
FREEZE_REFUSED_EXIT = 3
#: Exit code of an L8 ``--freeze`` refused because the point-in-time check of
#: FMP's market values (``lab_value.pit_verdict``) came out ``abort`` (operator
#: decision, 2026-12-02). Nothing is written and no return or gate is computed.
#: An abort is a property of FMP's data, not a transient gap, so the scheduler
#: records it once and stops re-fetching; an ``unmeasurable`` or missing check
#: exits with ``FREEZE_REFUSED_EXIT`` and is retried like a failed fetch.
PIT_ABORT_EXIT = 4
#: Exit code of an L8 ``--freeze`` refused because the PIT check came out
#: ``bring_to_operator`` (thin market-value coverage, not an abort): the freeze
#: is held until the operator releases it (``lab_scheduler --release-pit-coverage
#: l8``, which makes the scheduler pass ``--accept-pit-coverage``). Operator
#: decision on top of the 2026-12-02 gate, per the 2026-11-30 registration.
PIT_REVIEW_EXIT = 5
#: Studies whose read needs per-member vendor fetches (``report["fetch"]``
#: keys). Their ``--freeze`` is also refused with ``--no-gate`` or a
#: non-registered ``--start`` (review lr011; the reads of L1, L3, L5, L6 and L9
#: froze before this rule, through the scheduler, which passes neither).
FETCHED_INPUTS: Dict[str, Tuple[str, ...]] = {"l7": ("events",), "l8": ("facts", "market_caps")}


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

def read_candidates(conn: sqlite3.Connection) -> List[str]:
    """Every symbol ``price_bars`` holds, upper-cased and sorted."""
    rows = conn.execute("SELECT DISTINCT symbol FROM price_bars").fetchall()
    return sorted({str(r[0]).strip().upper() for r in rows if r and r[0]})


def read_candidates_file(path: Path) -> List[str]:
    """One symbol per line; ``#`` starts a comment."""
    out = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        token = line.split("#", 1)[0].strip().upper()
        if token:
            out.add(token)
    return sorted(out)


def read_vix(conn: sqlite3.Connection) -> pd.Series:
    """FRED VIXCLS closes from ``macro_history`` (empty if the table or the
    series is missing; the crash filter then counts every month as unknown
    and the report says how many)."""
    try:
        rows = conn.execute(
            "SELECT date, value FROM macro_history WHERE series_id = 'VIXCLS' ORDER BY date"
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("VIXCLS unavailable from macro_history: %s", exc)
        return pd.Series(dtype=float, name="VIXCLS")
    if not rows:
        return pd.Series(dtype=float, name="VIXCLS")
    idx = pd.to_datetime([str(r[0])[:10] for r in rows])
    vals = pd.to_numeric(pd.Series([r[1] for r in rows]), errors="coerce").to_numpy()
    return pd.Series(vals, index=idx, name="VIXCLS").dropna()


def read_fundamentals(conn: sqlite3.Connection, symbols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    """Point-in-time ``fundamentals_history`` rows per symbol (read-only):
    ``report_date``, ``as_of_day`` (the day the row was written), ``eps``,
    ``debt_to_equity``, ``market_cap``. Rows with no ``report_date`` are
    left out, the same as ``HistoricalStore.get_fundamentals_asof``."""
    wanted = {str(s).upper() for s in symbols}
    try:
        rows = conn.execute(
            "SELECT symbol, report_date, substr(as_of, 1, 10), eps, debt_to_equity, market_cap "
            "FROM fundamentals_history WHERE report_date IS NOT NULL"
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("fundamentals_history unavailable: %s", exc)
        return {}
    frame = pd.DataFrame(rows, columns=["symbol", *lab_quality.FUNDAMENTALS_COLUMNS])
    frame["symbol"] = frame["symbol"].astype(str).str.upper()
    frame = frame[frame["symbol"].isin(wanted)]
    if frame.empty:
        return {}
    frame["report_date"] = pd.to_datetime(frame["report_date"].astype(str).str[:10], errors="coerce")
    frame["as_of_day"] = pd.to_datetime(frame["as_of_day"], errors="coerce")
    for c in ("eps", "debt_to_equity", "market_cap"):
        frame[c] = pd.to_numeric(frame[c], errors="coerce")
    frame = frame.dropna(subset=["report_date", "as_of_day"])
    return {s: g.drop(columns="symbol").reset_index(drop=True) for s, g in frame.groupby("symbol")}


def edgar_fetch_facts(symbol: str) -> pd.DataFrame:
    """One symbol's EDGAR ratio history (``fetch_sneqr_quality_facts``,
    which never raises and returns an empty frame on any failure)."""
    from data.sneqr_quality_facts import fetch_sneqr_quality_facts

    return fetch_sneqr_quality_facts(symbol)


def load_edgar_facts(symbols: Sequence[str], fetch: FactsFetcher,
                     cache: Optional[Path], *, as_of: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    """EDGAR ratio rows for ``symbols``, from ``cache`` when it holds them.

    The cache is keyed by symbol and only grows: a symbol already in it is
    not refetched. Fetches are one at a time, because the EDGAR client
    throttles to SEC's published rate limit.

    ``as_of`` is the last day of the bars the read uses. A cache fetched
    before that day lacks the filings made since, so it is not used and
    every symbol is fetched again; a cache fetched on or after it is safe,
    because each row is used only from its own filed date on.

    Only symbols that came back with facts are cached. The EDGAR client
    returns an empty frame for any failure, so an empty result may be a
    rate limit or an outage, and it is fetched again on the next run
    rather than kept as permanently missing.
    """
    held: Dict[str, pd.DataFrame] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if isinstance(payload, dict) and payload.get("kind") == "edgar_sneqr_facts":
            cached_as_of = payload.get("as_of")
            if as_of is not None and (cached_as_of is None or str(cached_as_of) < str(as_of)):
                logger.info("EDGAR facts cache %s was fetched for %s, before %s; refetching",
                            cache, cached_as_of or "an unknown day", as_of)
            else:
                held = dict(payload["facts"])
                as_of = cached_as_of if as_of is None else max(str(as_of), str(cached_as_of))
    missing = [s for s in symbols if s not in held]
    for i, sym in enumerate(missing, 1):
        try:
            frame = fetch(sym)
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("no EDGAR facts for %s: %s", sym, exc)
            frame = None
        held[sym] = frame if frame is not None else pd.DataFrame(columns=["accrual_ratio", "gross_profitability"])
        if i % 50 == 0:
            logger.info("EDGAR facts: %d of %d fetched", i, len(missing))
    empty = [s for s in missing if held[s] is None or held[s].empty]
    if empty:
        logger.warning("EDGAR facts: %d of %d symbols came back empty; they are retried on the next run",
                       len(empty), len(missing))
    if cache is not None and len(empty) < len(missing):
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        keep = {s: f for s, f in held.items() if f is not None and not f.empty}
        pd.to_pickle({"kind": "edgar_sneqr_facts", "facts": keep, "as_of": as_of}, cache)
    return {s: held[s] for s in symbols}


def default_sector_map() -> Dict[str, str]:
    from data.sneqr_quality_facts import load_ticker_sectors

    return load_ticker_sectors()


def fmp_fetch_bars(tickers: List[str], start: str, end: str, variant: str) -> Dict[str, pd.DataFrame]:
    """FMP daily OHLCV per symbol for one adjustment ``variant``, with the
    same reshape path ``scripts/refresh_validations.py`` uses. A symbol that
    fails is logged and left out, never filled in."""
    import concurrent.futures

    from data import fmp_client
    from data.market_data import _fmp_bars_payload_to_df

    def one(sym: str) -> Tuple[str, Optional[pd.DataFrame]]:
        try:
            payload = fmp_client.historical_eod_full_range(sym, variant=variant, from_date=start, to_date=end)
            frame = _fmp_bars_payload_to_df(payload)
            if frame is None or frame.empty:
                return sym, None
            frame.index = pd.DatetimeIndex(frame.index).normalize()
            frame = frame[~frame.index.duplicated(keep="last")].sort_index()
            return sym, frame
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("no %s bars for %s: %s", variant, sym, exc)
            return sym, None

    out: Dict[str, pd.DataFrame] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, max(1, len(tickers)))) as pool:
        for sym, frame in pool.map(one, tickers):
            if frame is not None:
                out[sym] = frame
    return out


def wide(bars: Dict[str, pd.DataFrame], column: str) -> pd.DataFrame:
    """Dates by symbols for one OHLCV column."""
    series = {s: f[column] for s, f in bars.items() if column in f.columns}
    if not series:
        return pd.DataFrame()
    return pd.DataFrame(series).sort_index()


def load_bars(
    symbols: List[str],
    start: str,
    end: str,
    fetch: BarsFetcher,
    cache: Optional[Path],
    *,
    match_end: bool = True,
) -> Dict[str, Any]:
    """Return ``{"adj_close", "raw_close", "raw_volume", "requested",
    "fetched_returns", "fetched_universe", "end"}``, using ``cache`` when it
    exists and matches the request, and writing it after a fetch.

    ``match_end=False`` (the operator gave no ``--end``) reuses a cache made
    for the same symbols, start and variants whatever day it ended on, so a
    coverage run and the read made on a later day use the same bars; the
    returned ``"end"`` is the cached one. Only a cache that was itself made
    without ``--end`` is reused this way: one made for an explicit end date
    (an old window, say) is kept for runs that ask for that date.
    """
    key = {"symbols": symbols, "start": start, "end": end,
           "variants": [RETURNS_VARIANT, UNIVERSE_VARIANT]}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        cached_key = payload.get("key") if isinstance(payload, dict) else None
        same = cached_key == key
        if not same and not match_end and isinstance(cached_key, dict) and payload.get("end_defaulted"):
            same = {k: v for k, v in cached_key.items() if k != "end"} == {k: v for k, v in key.items() if k != "end"}
        if same:
            logger.info("using cached bars from %s (ending %s)", cache, cached_key.get("end"))
            data = dict(payload["data"])
            data["end"] = cached_key.get("end")
            return data
        logger.info("cache %s was made for a different request; refetching", cache)
    adj = fetch(symbols, start, end, RETURNS_VARIANT)
    raw = fetch(symbols, start, end, UNIVERSE_VARIANT)
    data = {
        "adj_close": wide(adj, "Close"),
        "raw_close": wide(raw, "Close"),
        "raw_volume": wide(raw, "Volume"),
        "requested": len(symbols),
        "fetched_returns": len(adj),
        "fetched_universe": len(raw),
        "end": end,
    }
    if cache is not None:
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        pd.to_pickle({"key": key, "data": data, "end_defaulted": not match_end}, cache)
    return data


# ---------------------------------------------------------------------------
# The read
# ---------------------------------------------------------------------------

def _window(series: pd.Series, start: Optional[pd.Timestamp]) -> pd.Series:
    s = series.dropna()
    return s.loc[start:] if start is not None else s


def compare(treatment: pd.Series, control: pd.Series, start: Optional[pd.Timestamp],
            seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS) -> Dict[str, Any]:
    """d_t = treatment - control on their common days from ``start``, with
    the bootstrap, the arms' correlation and the detectable Sharpe gain."""
    a = _window(treatment, start)
    b = _window(control, start)
    frame = pd.concat([a.rename("t"), b.rename("c")], axis=1, join="inner").dropna()
    d = frame["t"] - frame["c"]
    boot = lab_stats.moving_block_bootstrap_mean(d, seed=seed, n_draws=n_draws)
    rho = lab_stats.return_correlation(frame["t"], frame["c"])
    years = len(frame) / lab_stats.TRADING_DAYS_PER_YEAR
    return {
        "d_t": boot,
        "rho": rho,
        "years": years,
        "detectable_sharpe_gain": lab_stats.detectable_sharpe_gain(years, rho) if rho is not None else None,
        "sharpe_treatment": lab_stats.annualized_sharpe(frame["t"]),
        "sharpe_control": lab_stats.annualized_sharpe(frame["c"]),
        "max_drawdown_treatment": lab_stats.max_drawdown(frame["t"]),
        "max_drawdown_control": lab_stats.max_drawdown(frame["c"]),
    }


def equal_weight_book(data: Dict[str, Any], ew_universe: Dict[str, Any], cost_model: Any) -> "lab_books.BookResult":
    """``lab/control/equal_weight`` (the shared monthly book L5, L6 and L9 use)
    on this read's own bars."""
    cal = ew_universe["calendar"]
    return lab_books.simulate_book(
        "equal_weight", data["adj_close"].reindex(cal),
        lab_price_books.equal_weight_schedule(cal, ew_universe["universe"]), cost_model, SLEEVE_CASH,
        data["raw_close"].reindex(cal))


def equal_weight_guard_input(treatment: "lab_books.BookResult", equal_weight: "lab_books.BookResult",
                             comparison_start: Optional[pd.Timestamp], guard_start: Optional[pd.Timestamp], *,
                             seed: int = lab_stats.DEFAULT_SEED,
                             n_draws: int = lab_stats.DEFAULT_N_DRAWS) -> Dict[str, Any]:
    """Guard B's input (lab_README.md, 2026-11-25): the treatment's e_t against
    ``lab/control/equal_weight`` over the window L9's lottery is computed on,
    from the later of the group's comparison start and ``guard_start`` (L9's
    common start, which the scheduler reads from L9's frozen coverage) to the
    read's end. Exploratory; it never changes the group's decision rule.
    ``scripts/lab_guards.py`` checks that L9's window starts on the same day."""
    w0 = comparison_start
    if comparison_start is not None and guard_start is not None:
        w0 = max(comparison_start, guard_start)
    out: Dict[str, Any] = {"control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
                           "window_start": str(w0.date()) if w0 is not None else None,
                           "l9_common_start": str(guard_start.date()) if guard_start is not None else None,
                           "equal_weight_first_fill": (str(equal_weight.start.date())
                                                       if equal_weight.start is not None else None)}
    if w0 is None or equal_weight.start is None or equal_weight.start >= w0:
        out["reason"] = ("unavailable: the equal-weight book is not invested before the guard window "
                         "starts")
        return out
    out.update(compare(treatment.returns, equal_weight.returns, w0, seed, n_draws))
    return out


#: lab_README.md dated note of 2026-11-27 ("relative drawdown leg"): an arm whose
#: max drawdown is 30% or more still passes the drawdown leg if it is no more
#: than this many points (as a fraction) deeper than SPY's over the same days.
#: The same 15 points as the lab's paper safety stop against a control.
LAB_RELATIVE_DRAWDOWN_POINTS: float = 0.15
#: The words a lab gate verdict is read on (frozen reads carry them).
LAB_GATE_BASIS = lab_stats.LAB_GATE_BASIS


def _finite(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def lab_gate_verdict(summary: Dict[str, Any], arm_returns: pd.Series,
                     benchmark: Optional[pd.Series]) -> Dict[str, Any]:
    """The lab's gate verdict from a harness summary (lab_README rule 4 with the
    2026-11-27 relative drawdown leg).

    Passes only if DSR > ``DSR_MIN``, net Sharpe > ``NET_SHARPE_MIN``, the stress
    and universe-coverage flags are not False, and the drawdown leg passes:
    the harness's max drawdown below ``MAX_DRAWDOWN_MAX`` (absolute, as before)
    OR the arm's max drawdown over its window no more than
    ``LAB_RELATIVE_DRAWDOWN_POINTS`` deeper than ``benchmark``'s (SPY) on the
    same days. It can pass an arm the plain harness gate fails only through
    that relative leg. Without a usable benchmark the relative leg is None and
    only the absolute leg counts (fail closed). Never raises."""
    from validation.thresholds import DSR_MIN, MAX_DRAWDOWN_MAX, NET_SHARPE_MIN

    dsr, sharpe, dd = (_finite(summary.get(k)) for k in ("dsr", "sharpe", "max_drawdown"))
    dsr_pass = dsr is not None and dsr > DSR_MIN
    sharpe_pass = sharpe is not None and sharpe > NET_SHARPE_MIN
    abs_pass = dd is not None and dd < MAX_DRAWDOWN_MAX
    arm_dd = bench_dd = None
    rel_pass: Optional[bool] = None
    rel_reason = None
    a = lab_stats._clean(arm_returns) if arm_returns is not None else pd.Series(dtype=float)
    b = (lab_stats._clean(benchmark).reindex(a.index).dropna()
         if benchmark is not None and len(a) else pd.Series(dtype=float))
    if len(b) < lab_stats.MIN_OBS:
        rel_reason = (f"SPY returns cover {len(b)} of the arm's {len(a)} days (need {lab_stats.MIN_OBS}); "
                      "only the absolute leg counts")
    else:
        common = a.reindex(b.index)
        arm_dd, bench_dd = lab_stats.max_drawdown(common), lab_stats.max_drawdown(b)
        if arm_dd is None or bench_dd is None:
            rel_reason = "drawdown not measurable; only the absolute leg counts"
        else:
            rel_pass = bool(arm_dd >= bench_dd - LAB_RELATIVE_DRAWDOWN_POINTS)
    dd_pass = abs_pass or rel_pass is True
    deployable = bool(dsr_pass and sharpe_pass and dd_pass
                      and summary.get("stress_gate_passed") is not False
                      and summary.get("universe_coverage_ok") is not False)
    return {
        "deployable": deployable,
        "dsr_pass": dsr_pass,
        "sharpe_pass": sharpe_pass,
        "drawdown_absolute_pass": abs_pass,
        "drawdown_relative_pass": rel_pass,
        "drawdown_relative_reason": rel_reason,
        # Negative fractions over the same days (lab_stats.max_drawdown).
        "drawdown_window": arm_dd,
        "benchmark_drawdown": bench_dd,
        "benchmark": CALENDAR_SYMBOL,
        "relative_drawdown_points": LAB_RELATIVE_DRAWDOWN_POINTS,
    }


def gate_book(book: lab_books.BookResult, start: Optional[pd.Timestamp], study: str,
              reports_dir: Path, harness_cls: Any = None, cost_model: Any = None,
              n_cpcv_splits: int = 6, n_test_splits: int = 2,
              benchmark: Optional[pd.Series] = None) -> Dict[str, Any]:
    """Run one arm through the harness gate and read it by the lab's rule
    (``lab_gate_verdict``; ``benchmark`` is SPY's daily return). Never raises:
    a failure is returned as ``{"deployable": False, "error": ...}``."""
    name = f"lab_{study}_{book.name}"
    try:
        if harness_cls is None:
            from validation.harness import StrategyValidationHarness as harness_cls  # noqa: N813
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        from scripts.refresh_validations import _make_strategy_fn

        r = _window(book.returns, start)
        if len(r) < lab_stats.MIN_OBS:
            raise RuntimeError(f"only {len(r)} days of returns")
        X = pd.DataFrame({
            "exposure": book.exposure.reindex(r.index).fillna(0.0),
            "cost": book.costs.reindex(r.index).fillna(0.0),
        }, index=r.index)
        strategy_fn = _make_strategy_fn({book.name: r}, turnover=0.0)
        reports_dir.mkdir(parents=True, exist_ok=True)
        harness = harness_cls(
            strategy_fn=strategy_fn,
            # The names the arm held at any fill: what its universe really was.
            universe_fn=lambda *_, u=sorted({s for v in book.holdings.values() for s in v}): u,
            cost_model=cost_model,
            n_cpcv_splits=n_cpcv_splits,
            n_test_splits=n_test_splits,
            reports_dir=str(reports_dir),
            record_to_history_db=False,
        )
        report = harness.run(
            start_date=str(r.index[0].date()),
            end_date=str(r.index[-1].date()),
            X=X,
            y=r,
            strategy_name=name,
        )
        summary = report.to_summary_dict()
        keep = ("deployable", "sharpe", "dsr", "max_drawdown", "report_date")
        out = {k: summary.get(k) for k in keep}
        # PBO ranks the in-sample best of several configurations against the
        # out-of-sample median. An arm is one configuration, so the best is
        # the median and PBO is 0 by construction: it is reported as not
        # measurable, never as a pass (lab_README.md dated note, 2026-11-25).
        out["pbo"] = None
        out["pbo_note"] = "not measurable: one configuration per arm, so the harness's PBO is 0 by construction"
        out["harness_pbo"] = summary.get("pbo")
        out["n_trials"] = 1
        # The harness's own verdict (30% absolute drawdown) is kept for the record;
        # the lab reads its rule 4 with the relative drawdown leg.
        out["harness_deployable"] = summary.get("deployable")
        out.update(lab_gate_verdict(summary, r, benchmark))
        out["gate_basis"] = LAB_GATE_BASIS
        return out
    except Exception as exc:  # noqa: BLE001 -- a gate failure is a result, not a crash
        logger.error("gate failed for %s: %s", name, exc, exc_info=True)
        return {"deployable": False, "error": str(exc)}


def run_l1(data: Dict[str, Any], vix: pd.Series, exclusions: Iterable[str], exclusions_sha: Optional[str],
           cost_model: Any, *, seed: int = lab_stats.DEFAULT_SEED,
           n_draws: int = lab_stats.DEFAULT_N_DRAWS, gate: Optional[Callable[..., Dict[str, Any]]] = None,
           rule: UniverseRule = UniverseRule(),
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L1's books from loaded bars and compute its read. With
    ``ew_universe`` (``price_universe``'s result) it also reports guard B's
    input, ``guard_inputs.e_t_vs_equal_weight``."""
    u = l1_universe(data, exclusions, exclusions_sha, rule)
    calendar = u["calendar"]
    closes = data["adj_close"].reindex(calendar)
    raw = data["raw_close"]
    # The crash filter reads SPY's price level, as the study registers it,
    # so it gets the as-traded closes; the adjusted series is the calendar.
    spy_price = raw[CALENDAR_SYMBOL].reindex(calendar)
    trade_prices = raw.reindex(calendar)
    universe, uni_diag = u["universe"], u["diagnostics"]
    built = lab_books.build_l1_books(closes, universe, spy_price, vix, cost_model, sleeve_cash=SLEEVE_CASH,
                                     trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None

    report: Dict[str, Any] = {
        "study": "l1_momentum",
        "labels": {"treatment": "managed", "control": "raw"},
        "primary": "d_t = managed - raw, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["managed"].returns, books["raw"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["managed"].returns, books["raw"].returns, sub0, seed, n_draws),
        "exploratory": {
            "managed_vs_control": compare(books["managed"].returns, books["control"].returns, t0, seed, n_draws),
            "raw_vs_control": compare(books["raw"].returns, books["control"].returns, t0, seed, n_draws),
            "band_only_vs_raw": compare(books["band_only"].returns, books["raw"].returns, t0, seed, n_draws),
            "crash_filter_months": built["crash_filter_months"],
            "vix_unknown_months": built["vix_unknown_months"],
        },
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "params": asdict(built["params"]),
        "universe": {
            "rule": asdict(rule),
            "exclusions_sha256": exclusions_sha,
            "rebalances": len(uni_diag),
            "short_rebalances": int(sum(1 for d in uni_diag if d["short_by"] > 0)),
            "min_size": int(min((d["size"] for d in uni_diag), default=0)),
            "by_rebalance": uni_diag,
        },
        "exposure_log": built["exposure_log"],
    }
    if ew_universe is not None:
        report["guard_inputs"] = {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["managed"], equal_weight_book(data, ew_universe, cost_model), t0, guard_start,
            seed=seed, n_draws=n_draws)}
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("raw", "managed", "control")}
    return report


def lab_calendar(data: Dict[str, Any], extra_sessions: Iterable[Any] = ()) -> pd.DatetimeIndex:
    """The trading calendar: the sessions SPY's adjusted closes cover, plus
    ``extra_sessions`` (dates with no prices). Only the live lab sleeves pass
    ``extra_sessions`` (``scripts/lab_sleeve_build.py``): the next NYSE session
    after the last bar, so the last bar's month or week is seen as complete and
    its fill day is known. No price is ever added for those dates. Raises when
    SPY is missing."""
    adj = data["adj_close"]
    if CALENDAR_SYMBOL not in adj.columns or adj[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY bars are missing; they are the trading calendar")
    cal = pd.DatetimeIndex(adj[CALENDAR_SYMBOL].dropna().index)
    extra = pd.DatetimeIndex([pd.Timestamp(d).normalize() for d in extra_sessions])
    if len(extra):
        cal = cal.union(extra)
    return pd.DatetimeIndex(sorted(cal.unique()))


def l1_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L1's calendar, monthly signal days and point-in-time universe. The
    first signal day needs a full universe window and 12-1 momentum."""
    raw = data["raw_close"]
    calendar = lab_calendar(data, extra_sessions)
    if CALENDAR_SYMBOL not in raw.columns or raw[CALENDAR_SYMBOL].dropna().empty:
        raise RuntimeError("SPY's as-traded closes are missing; the crash filter reads SPY's price level")
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, 252))]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def l3_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L3's calendar, quarterly signal days and point-in-time universe.

    Separate from :func:`run_l3` because the EDGAR facts are fetched only for
    the names that are ever in the universe, which needs the universe first.
    """
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, max(rule.window, lab_quality.L3Params().low_vol_window + 1))]
    signals = lab_books.month_end_signal_days(calendar, months=lab_quality.REBALANCE_MONTHS, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def _universe_block(u: Dict[str, Any]) -> Dict[str, Any]:
    diag = u["diagnostics"]
    return {
        "rule": asdict(u["rule"]),
        "exclusions_sha256": u["exclusions_sha256"],
        "rebalances": len(diag),
        "short_rebalances": int(sum(1 for d in diag if d["short_by"] > 0)),
        "min_size": int(min((d["size"] for d in diag), default=0)),
        "names_ever_in": len(u["members"]),
        "by_rebalance": diag,
    }


def _sector_coverage(members: Sequence[str], sector_of: Dict[str, str]) -> Dict[str, Any]:
    labelled = [m for m in members if sector_of.get(m)]
    counts: Dict[str, int] = {}
    for m in labelled:
        counts[str(sector_of[m])] = counts.get(str(sector_of[m]), 0) + 1
    return {"names": len(members), "with_sector": len(labelled), "by_sector": dict(sorted(counts.items()))}


def run_l3(data: Dict[str, Any], u: Dict[str, Any], edgar_facts: Dict[str, pd.DataFrame],
           fundamentals: Dict[str, pd.DataFrame], sector_of: Dict[str, str], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
           peer_groups_fn: Optional[Callable[..., Any]] = None,
           ew_universe: Optional[Dict[str, Any]] = None,
           guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L3's books and compute its read. With ``coverage_only`` the
    report holds the input coverage and the universe, and no returns."""
    closes = data["adj_close"].reindex(u["calendar"])
    raw_close = data["raw_close"].reindex(u["calendar"])
    built = lab_quality.build_l3_books(
        closes, raw_close, u["universe"], edgar_facts, fundamentals, sector_of, cost_model,
        sleeve_cash=SLEEVE_CASH, peer_groups_fn=peer_groups_fn, min_start=pd.Timestamp(L3_STUDY_START),
        coverage_only=coverage_only,
    )
    report: Dict[str, Any] = {
        "study": "l3_quality",
        "labels": {"treatment": "quality", "control": "multifactor"},
        "primary": "d_t = quality - multifactor, net daily return",
        "coverage_by_year": lab_quality.coverage_by_year(built["coverage"]),
        "sectors": _sector_coverage(u["members"], sector_of),
        "params": asdict(built["params"]),
        "universe": _universe_block(u),
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books["quality"].returns, books["multifactor"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["quality"].returns, books["multifactor"].returns, sub0, seed, n_draws),
        "exploratory": {
            "quality_vs_control": compare(books["quality"].returns, books["control"].returns, t0, seed, n_draws),
            "multifactor_vs_control": compare(books["multifactor"].returns, books["control"].returns, t0, seed, n_draws),
        },
        # Every arm summarized over the comparison window, like the read.
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "coverage_by_rebalance": built["coverage"],
    })
    if ew_universe is not None:
        report["guard_inputs"] = {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["quality"], equal_weight_book(data, ew_universe, cost_model), t0, guard_start,
            seed=seed, n_draws=n_draws)}
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("quality", "multifactor", "control")}
    return report


def price_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                   rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                   results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L5 and L6's calendar and monthly point-in-time universe (as L1's)."""
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, rule.window)]
    signals = lab_books.month_end_signal_days(calendar, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def run_price_study(study: str, data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
                    seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
                    gate: Optional[Callable[..., Dict[str, Any]]] = None,
                    coverage_only: bool = False,
                    guard_start: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
    """Build L5's or L6's books against the shared equal-weight control and
    compute the read. With ``coverage_only`` the report holds each arm's
    membership counts and name turnover, and no returns."""
    if study not in PRICE_STUDIES:
        raise ValueError(f"not a price study: {study}")
    trt = PRICE_STUDIES[study]
    cal = u["calendar"]
    closes = data["adj_close"].reindex(cal)
    trade_prices = data["raw_close"].reindex(cal)
    if study == "l5":
        params: Any = lab_price_books.L5Params()
        sch = lab_price_books.l5_schedules(closes, u["universe"], params)
    else:
        params = lab_price_books.L6Params()
        sch = lab_price_books.l6_schedules(closes, u["universe"], params)
    report: Dict[str, Any] = {
        "study": STUDY_FILES[study],
        "labels": {"treatment": trt, "control": "equal_weight"},
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": f"d_t = {trt} - equal_weight, net daily return",
        "params": asdict(params),
        "universe": _universe_block(u),
        "membership": {
            # From the first fill that holds names, as the books trade it:
            # L6's empty warm-up months are not counted (batch review #7).
            trt: lab_price_books.name_turnover(lab_price_books.from_first_holding(sch[trt])),
            "equal_weight": lab_price_books.name_turnover(
                lab_price_books.equal_weight_schedule(cal, u["universe"])),
            "by_signal": sch["log"],
        },
    }
    if coverage_only:
        report["coverage_only"] = True
        return report
    build = lab_price_books.build_l5_books if study == "l5" else lab_price_books.build_l6_books
    built = build(closes, u["universe"], cost_model, sleeve_cash=SLEEVE_CASH, params=params,
                  trade_prices=trade_prices)
    books: Dict[str, lab_books.BookResult] = built["books"]
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    exploratory: Dict[str, Any] = {
        "gross_d_t": compare(books[trt].gross_returns, books["equal_weight"].gross_returns, t0, seed, n_draws),
        f"{trt}_vs_control": compare(books[trt].returns, books["control"].returns, t0, seed, n_draws),
    }
    if study == "l5":
        exploratory["earnings_week_cut"] = (
            "not computed: needs the FMP /earnings events cache that L7's coverage pass (lab PR 2) builds")
    else:
        exploratory["beta_alpha_vs_equal_weight"] = lab_price_books.beta_alpha(
            books[trt].returns, books["equal_weight"].returns, t0)
        exploratory["overlap_with_l3_multifactor"] = (
            "not computed: needs L3's books, which this run does not build")
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "primary_read": compare(books[trt].returns, books["equal_weight"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books[trt].returns, books["equal_weight"].returns, sub0, seed, n_draws),
        "exploratory": exploratory,
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books[trt], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in (trt, "equal_weight", "control")}
    return report


# ---------------------------------------------------------------------------
# Studies L7 and L8: coverage-only passes (lab plan PR 2). No returns.
# ---------------------------------------------------------------------------

def fmp_fetch_events(symbol: str) -> Optional[List[Dict[str, Any]]]:
    """One symbol's FMP ``/earnings`` rows through the shared FMP client
    (``fetch_earnings_rows``, strict: ``None`` when the fetch failed, ``[]``
    when FMP lists none). Read-only; nothing is written to the database."""
    from data.fmp_feeds_company import fetch_earnings_rows

    return fetch_earnings_rows(symbol, strict=True)


def edgar_fetch_value_facts(symbol: str) -> Optional[Dict[str, Any]]:
    """One symbol's EDGAR company facts, trimmed to L8's concepts, through
    ``data/edgar_fundamentals.py`` (its SEC throttle and breaker).

    ``{}`` when EDGAR answered that there is nothing: the symbol is not in
    SEC's (loaded) ticker map, or its company facts are a 404. ``None`` when
    the fetch failed (the ticker map did not load, the breaker is open, a
    429/5xx or a transport error), so a failure is never read as "no facts"
    (operator decision 4(a), 2026-11-30; review lr009/lr024)."""
    import urllib.error

    from data import edgar_fundamentals as ef

    cik = ef.get_cik(symbol)
    if not cik:
        if not ef._cik_cache:  # the ticker map did not load: a failure, not an answer
            logger.warning("SEC ticker map unavailable; %s's facts not fetched", symbol)
            return None
        logger.warning("no CIK for %s", symbol)
        return {}
    try:
        payload = json.loads(ef._http_get(ef.SEC_FACTS_URL_TEMPLATE.format(cik=cik)).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}
        logger.warning("EDGAR facts for %s failed: HTTP %s", symbol, exc.code)
        return None
    except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter: a failure, retried next run
        logger.warning("EDGAR facts for %s failed: %s", symbol, exc)
        return None
    return lab_value.trim_companyfacts(payload)


def fetch_failures(results: Mapping[str, Any], requested: Sequence[str]) -> Dict[str, Any]:
    """How many of ``requested`` came back failed (``None``), as distinct from
    the vendor's real empty answer (``[]`` / ``{}``). Recorded in every L7 and
    L8 read (``report["fetch"]``); a ``--freeze`` with any failure is refused."""
    failed = sorted(str(s) for s in requested if results.get(s) is None)
    return {"requested": int(len(requested)), "failed": int(len(failed)), "failed_symbols": failed}


def fmp_fetch_market_caps(symbol: str, start: str, end: str) -> Optional[List[Dict[str, Any]]]:
    """One symbol's FMP daily market values, ``start`` to ``end``
    (``fmp_client.historical_market_cap``, the shared client). ``None`` when
    the fetch failed (retried next run); ``[]`` when FMP lists none."""
    from data import fmp_client

    try:
        return fmp_client.historical_market_cap(symbol, from_date=start, to_date=end)
    except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
        logger.warning("no FMP market values for %s: %s", symbol, exc)
        return None


def load_symbol_cache(symbols: Sequence[str], fetch: Callable[[str], Any], cache: Optional[Path], *,
                      kind: str, as_of: Optional[str], keep: Callable[[Any], bool]) -> Dict[str, Any]:
    """Per-symbol fetch results for ``symbols``, from ``cache`` when it holds
    them, as :func:`load_edgar_facts` does for L3 (one at a time; a cache
    fetched before ``as_of`` is refetched whole; a fetched result is cached
    only when ``keep(result)``, so a failure is retried on the next run).

    The cache names its ``kind``. A file of another kind (L3's facts, say) is
    refused, never overwritten. Written atomically. A symbol whose fetch
    failed maps to ``None``.
    """
    held: Dict[str, Any] = {}
    if cache is not None and Path(cache).exists():
        payload = pd.read_pickle(cache)  # nosec B301 - the operator's own cache file, written by this script
        if not (isinstance(payload, dict) and payload.get("kind") == kind):
            found = payload.get("kind") if isinstance(payload, dict) else type(payload).__name__
            raise RuntimeError(f"{cache} holds {found!r}, not {kind!r}; pass a separate cache file")
        cached_as_of = payload.get("as_of")
        if as_of is not None and (cached_as_of is None or str(cached_as_of) < str(as_of)):
            logger.info("%s cache %s was fetched for %s, before %s; refetching",
                        kind, cache, cached_as_of or "an unknown day", as_of)
        else:
            held = dict(payload["items"])
            as_of = cached_as_of if as_of is None else max(str(as_of), str(cached_as_of))
    missing = [s for s in symbols if s not in held]
    fetched: Dict[str, Any] = {}
    for i, sym in enumerate(missing, 1):
        try:
            fetched[sym] = fetch(sym)
        except Exception as exc:  # noqa: BLE001 -- per-symbol dead-letter
            logger.warning("%s fetch failed for %s: %s", kind, sym, exc)
            fetched[sym] = None
        if i % 50 == 0:
            logger.info("%s: %d of %d fetched", kind, i, len(missing))
    kept = {s: v for s, v in fetched.items() if keep(v)}
    if len(kept) < len(missing):
        logger.warning("%s: %d of %d symbols came back failed or empty; they are retried on the next run",
                       kind, len(missing) - len(kept), len(missing))
    if cache is not None and kept:
        Path(cache).parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache) + ".tmp")
        pd.to_pickle({"kind": kind, "items": {**held, **kept}, "as_of": as_of}, tmp)
        tmp.replace(cache)
    merged = {**held, **fetched}
    return {s: merged.get(s) for s in symbols}


def l8_universe(data: Dict[str, Any], exclusions: Iterable[str], exclusions_sha: Optional[str],
                rule: UniverseRule = UniverseRule(), *, extra_sessions: Iterable[Any] = (),
                results_out: Optional[Dict[pd.Timestamp, Any]] = None) -> Dict[str, Any]:
    """L8's calendar, quarterly signal days (last session of March, June,
    September and December) and point-in-time universe. ``extra_sessions`` as
    in :func:`lab_calendar` (the live builder's next session, no prices)."""
    calendar = lab_calendar(data, extra_sessions)
    first_ok = calendar[min(len(calendar) - 1, rule.window)]
    signals = lab_books.month_end_signal_days(calendar, months=lab_value.REBALANCE_MONTHS, start=first_ok)
    universe, diag = lab_books.pit_universe(
        data["raw_close"], data["raw_volume"], calendar, signals,
        rule=rule, exclusions=exclusions, exclusions_sha256=exclusions_sha, results_out=results_out,
    )
    members = sorted({m for v in universe.values() for m in v})
    return {"calendar": calendar, "signals": signals, "universe": universe, "diagnostics": diag,
            "members": members, "rule": rule, "exclusions_sha256": exclusions_sha}


def last_bar_day(data: Dict[str, Any]) -> pd.Timestamp:
    """The last session with a SPY bar (the live builder's calendar may end
    with one more session that has no prices)."""
    return pd.Timestamp(data["adj_close"][CALENDAR_SYMBOL].dropna().index.max())


def l7_event_inputs(data: Dict[str, Any], u: Dict[str, Any],
                    events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]],
                    params: lab_events.L7Params = lab_events.L7Params(), *,
                    bounded_split: bool = False) -> Dict[str, Any]:
    """L7's usable events as the coverage pass reads them (registered rules,
    the split check and its cutoffs), dated no later than the last bar.
    ``bounded_split`` is the exploratory split flag of decision 4(c) (never the
    registered read)."""
    cal = u["calendar"]
    as_of = last_bar_day(data)
    members = [m for m in u["members"]]
    fetched = {s: events_by_symbol.get(s) for s in members if events_by_symbol.get(s) is not None}
    es = lab_events.usable_events(fetched, as_of=as_of, params=params)
    cols = [m for m in members if m in data["raw_close"].columns and m in data["adj_close"].columns]
    splits = lab_events.split_days(data["raw_close"].reindex(cal)[cols], data["adj_close"].reindex(cal)[cols],
                                   params.split_threshold)
    split_rows, cutoffs = lab_events.split_check(es.usable, splits, bounded=bounded_split)
    es = lab_events.apply_split_cutoffs(es, cutoffs)
    return {"as_of": as_of, "members": members, "fetched": fetched, "event_set": es,
            "split_rows": split_rows, "cutoffs": cutoffs}


def run_l7_coverage(data: Dict[str, Any], u: Dict[str, Any],
                    events_by_symbol: Dict[str, Optional[List[Dict[str, Any]]]],
                    params: lab_events.L7Params = lab_events.L7Params()) -> Dict[str, Any]:
    """L7's coverage pass: usable events, the split check, coverage by year
    and the registered window. No book, no return."""
    inp = l7_event_inputs(data, u, events_by_symbol, params)
    as_of, members, fetched, es = inp["as_of"], inp["members"], inp["fetched"], inp["event_set"]
    split_rows, cutoffs = inp["split_rows"], inp["cutoffs"]
    usable = es.usable
    table = lab_events.coverage_by_year(usable, u["universe"], end=as_of)
    first = usable.groupby("symbol")["event_date"].min() if not usable.empty else pd.Series(dtype="datetime64[ns]")
    return {
        "study": STUDY_FILES["l7"],
        "coverage_only": True,
        "labels": {"treatment": "top_surprise", "control": "all_reporters"},
        "events_coverage": table,
        "window": lab_events.window_start(table, end=as_of, params=params),
        "drops_by_year": es.drops_by_year(),
        "split_check": split_rows,
        "split_flagged": sorted(cutoffs),
        "events": {
            "symbols_requested": len(members),
            "symbols_fetched": len(fetched),
            "fetch_failed": len(members) - len(fetched),
            "symbols_with_rows": int(sum(1 for v in fetched.values() if v)),
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "symbols_with_usable": int(usable["symbol"].nunique()) if not usable.empty else 0,
            # A shallow history here (a recent median first event) would mean
            # the vendor returned only recent rows, not that names lack events.
            "first_usable_event_min": first.min().strftime("%Y-%m-%d") if len(first) else None,
            "first_usable_event_median": (first.sort_values().iloc[len(first) // 2].strftime("%Y-%m-%d")
                                          if len(first) else None),
        },
        "params": asdict(params),
        "universe": _universe_block(u),
    }


def _mv_check_block(rows: List[Dict[str, Any]], with_market_caps: bool) -> Dict[str, Any]:
    """The share-class screen's per-year table and the pre-registered
    point-in-time verdict (l8_value.md, 2026-11-30, later). Pops the raw
    per-name ratios out of ``rows`` so the printed rows stay small."""
    if not with_market_caps:
        return {"mv_check_by_year": [], "pit_check": {"verdict": "unmeasurable",
                                                      "reasons": ["the share-class screen was not applied"]}}
    by_year = lab_value.mv_check_by_year(rows)
    verdict = lab_value.pit_verdict(rows)
    for r in rows:
        r.pop("abs_log_mv_ratios", None)
    return {"mv_check_by_year": by_year, "pit_check": verdict}


def run_l8_coverage(data: Dict[str, Any], u: Dict[str, Any], facts: Dict[str, Any], sector_of: Dict[str, str], *,
                    peer_groups_fn: Optional[Callable[..., Any]] = None,
                    params: lab_value.L8Params = lab_value.L8Params(),
                    market_caps: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """L8's coverage pass: E/P status per name per quarterly signal day, by
    year and by sector. No book, no return. With ``market_caps`` (FMP rows or
    series per symbol) the share-class screen of 2026-11-30 is applied."""
    cal = u["calendar"]
    mcaps = None if market_caps is None else {s: lab_value.market_cap_series(v) for s, v in market_caps.items()}
    rows = lab_value.l8_coverage(data["raw_close"].reindex(cal), data["adj_close"].reindex(cal), u["universe"],
                                 facts, sector_of, params=params, peer_groups_fn=peer_groups_fn,
                                 market_caps=mcaps)
    mv_block = _mv_check_block(rows, market_caps is not None)
    return {
        **mv_block,
        "study": STUDY_FILES["l8"],
        "coverage_only": True,
        "labels": {"treatment": "cheap", "control": "equal_weight"},
        "value_coverage": lab_value.coverage_by_year(rows),
        "value_by_sector": lab_value.coverage_by_sector(rows),
        "multi_class_names": sorted({n for r in rows for n in r["multi_class_names"]}),
        "ifrs_no_dei_names": sorted({n for r in rows for n in r["ifrs_no_dei_names"]}),
        "mv_mismatch_names": sorted({n for r in rows for n in r.get("mv_mismatch_names", ())}),
        "share_class_screen": ("FMP market-value cross-check, factor " + f"{params.mv_band:g}"
                               if market_caps is not None else "not applied"),
        "coverage_by_rebalance": rows,
        "sectors": _sector_coverage(u["members"], sector_of),
        "l8_inputs": {"edgar_symbols_with_facts": int(sum(1 for f in facts.values() if f))},
        "params": asdict(params),
        "universe": _universe_block(u),
    }


def _comparison_start(books: Sequence["lab_books.BookResult"], calendar: pd.DatetimeIndex,
                      floor: str) -> Optional[pd.Timestamp]:
    """The first session on or after ``floor`` on which every book has started."""
    starts = [b.start for b in books]
    if any(st is None for st in starts):
        return None
    cal = pd.DatetimeIndex(calendar)
    after = cal[cal >= pd.Timestamp(floor)]
    if not len(after):
        return None
    return max([pd.Timestamp(after[0])] + [pd.Timestamp(st) for st in starts])


def bounded_split_d_t(data: Dict[str, Any], u: Dict[str, Any],
                      events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any,
                      t0: Optional[pd.Timestamp], *, params: lab_events.L7Params, book_params: lab_events.L7BookParams,
                      seed: int, n_draws: int, registered_flagged: Mapping[str, Any]) -> Dict[str, Any]:
    """EXPLORATORY, NOT GATING (operator decision 4(c), 2026-11-30): d_t with
    the bounded split flag (sqrt(f) < ratio < f * sqrt(f)), so a name whose
    EPS moved a lot across a split for real keeps its pre-split events. Same
    books, window and draws as the primary d_t; only the split cutoffs differ.
    It decides nothing: the registered read is the primary d_t."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params, bounded_split=True)
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_events.l7_schedules(inp["event_set"].usable, raw, closes, u["universe"], params=book_params,
                                    split_threshold=params.split_threshold)
    books = {arm: lab_books.simulate_book(arm, closes, built["schedules"][arm], cost_model, SLEEVE_CASH, raw)
             for arm in ("all_reporters", "top_surprise")}
    flagged = sorted(inp["cutoffs"])
    out: Dict[str, Any] = {
        "exploratory": True, "gating": False,
        "rule": "split flagged only when sqrt(f) < EPS ratio < f*sqrt(f) (decision 4(c), 2026-11-30)",
        "split_flagged": flagged,
        "unflagged_vs_registered": sorted(set(registered_flagged) - set(flagged)),
        "comparison_start": str(t0.date()) if t0 is not None else None,
    }
    if t0 is None:
        out["d_t"] = {"reason": "unavailable: the registered read has no comparison start"}
        return out
    out.update(compare(books["top_surprise"].returns, books["all_reporters"].returns, t0, seed, n_draws))
    return out


def run_l7(data: Dict[str, Any], u: Dict[str, Any],
           events_by_symbol: Mapping[str, Optional[List[Dict[str, Any]]]], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None,
           guard_start: Optional[pd.Timestamp] = None,
           params: lab_events.L7Params = lab_events.L7Params(),
           book_params: lab_events.L7BookParams = lab_events.L7BookParams()) -> Dict[str, Any]:
    """L7's books and read (``docs/experiments/l7_earnings_drift.md``):
    top_surprise against all_reporters, net daily, from the registered
    2005-01-01 start. The shared random and equal-weight controls are built
    for the exploratory comparisons (never gated here: the random control's
    gate is read from the monthly reads L1, L5 and L6 only, and the
    equal-weight arm's from L5, L6 and L8)."""
    cal = u["calendar"]
    inp = l7_event_inputs(data, u, events_by_symbol, params)
    es = inp["event_set"]
    usable = es.usable
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_events.l7_schedules(usable, raw, closes, u["universe"], params=book_params,
                                    split_threshold=params.split_threshold)
    sch = built["schedules"]
    books: Dict[str, lab_books.BookResult] = {
        arm: lab_books.simulate_book(arm, closes, sch[arm], cost_model, SLEEVE_CASH, raw)
        for arm in ("all_reporters", "top_surprise")}
    books["control"] = lab_books.simulate_book("control", closes, lab_price_books.random_schedule(cal, u["universe"]),
                                               cost_model, SLEEVE_CASH, raw)
    books["equal_weight"] = lab_books.simulate_book(
        "equal_weight", closes, lab_price_books.equal_weight_schedule(cal, u["universe"]), cost_model,
        SLEEVE_CASH, raw)
    t0 = _comparison_start([books["top_surprise"], books["all_reporters"]], cal, book_params.study_start)
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    table = lab_events.coverage_by_year(usable, u["universe"], end=inp["as_of"])
    window = lab_events.window_start(table, end=inp["as_of"], params=params)
    ev = built["events"]
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l7"],
        "labels": {"treatment": "top_surprise", "control": "all_reporters"},
        "control_sleeve_id": "lab/l7_earnings_drift/all_reporters",
        "primary": "d_t = top_surprise - all_reporters, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "registered_start": book_params.study_start,
        "window_recomputed": window,
        "window_matches_registered": window.get("start_date") == book_params.study_start,
        "params": asdict(params),
        "book_params": asdict(book_params),
        "universe": _universe_block(u),
        "events": {
            "rows": int(len(es.rows)),
            "usable": int(len(usable)),
            "split_flagged": sorted(inp["cutoffs"]),
            "by_status": {st: int((ev["status"] == st).sum()) if len(ev) else 0
                          for st in lab_events.EVENT_STATUSES},
            "top_surprise": int(ev["top_surprise"].sum()) if len(ev) and "top_surprise" in ev else 0,
            "holding_intervals": built["intervals"],
        },
        "events_by_year": built["events_by_year"],
        "drops_by_year": es.drops_by_year(),
    }
    if t0 is None:
        report["primary_read"] = {"d_t": {"reason": "unavailable: an arm never held a name"}, "years": None,
                                  "rho": None, "detectable_sharpe_gain": None, "sharpe_treatment": None,
                                  "sharpe_control": None, "max_drawdown_treatment": None,
                                  "max_drawdown_control": None}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    report.update({
        "primary_read": compare(books["top_surprise"].returns, books["all_reporters"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["top_surprise"].returns, books["all_reporters"].returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": compare(books["top_surprise"].gross_returns, books["all_reporters"].gross_returns, t0,
                                 seed, n_draws),
            "top_surprise_vs_control": compare(books["top_surprise"].returns, books["control"].returns, t0,
                                               seed, n_draws),
            "all_reporters_vs_control": compare(books["all_reporters"].returns, books["control"].returns, t0,
                                                seed, n_draws),
            "top_surprise_vs_equal_weight": compare(books["top_surprise"].returns,
                                                    books["equal_weight"].returns, t0, seed, n_draws),
            "all_reporters_vs_equal_weight": compare(books["all_reporters"].returns,
                                                     books["equal_weight"].returns, t0, seed, n_draws),
            "d_t_bounded_split_flag": bounded_split_d_t(data, u, events_by_symbol, cost_model, t0, params=params,
                                                        book_params=book_params, seed=seed, n_draws=n_draws,
                                                        registered_flagged=inp["cutoffs"]),
            "revenue_surprise_version": "not computed: exploratory, not built in lab plan PR 4",
            "surprise_scaled_by_8_quarter_sd": "not computed: exploratory, not built in lab plan PR 4",
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["top_surprise"], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("top_surprise", "all_reporters")}
    return report


def run_l8(data: Dict[str, Any], u: Dict[str, Any], ew_universe: Dict[str, Any], facts: Dict[str, Any],
           market_caps: Mapping[str, Any], sector_of: Dict[str, str], cost_model: Any, *,
           seed: int = lab_stats.DEFAULT_SEED, n_draws: int = lab_stats.DEFAULT_N_DRAWS,
           gate: Optional[Callable[..., Dict[str, Any]]] = None,
           peer_groups_fn: Optional[Callable[..., Any]] = None,
           guard_start: Optional[pd.Timestamp] = None,
           params: lab_value.L8Params = lab_value.L8Params()) -> Dict[str, Any]:
    """L8's books and read (``docs/experiments/l8_value.md``): cheap (quarterly,
    sector-neutral E/P band, with the share-class screen) against the shared
    monthly ``lab/control/equal_weight``. Both arms are gated (rule 4: the
    group trades only if both pass); the random control is exploratory."""
    cal = u["calendar"]
    mcaps = {s: lab_value.market_cap_series(v) for s, v in market_caps.items()}
    closes = data["adj_close"].reindex(cal)
    raw = data["raw_close"].reindex(cal)
    built = lab_value.build_l8_books(raw, closes, u["universe"], facts, sector_of, mcaps, cost_model,
                                     sleeve_cash=SLEEVE_CASH, params=params, peer_groups_fn=peer_groups_fn)
    books: Dict[str, lab_books.BookResult] = dict(built["books"])
    books["equal_weight"] = equal_weight_book(data, ew_universe, cost_model)
    ecal = ew_universe["calendar"]
    books["control"] = lab_books.simulate_book(
        "control", data["adj_close"].reindex(ecal), lab_price_books.random_schedule(ecal, ew_universe["universe"]),
        cost_model, SLEEVE_CASH, data["raw_close"].reindex(ecal))
    t0 = built["comparison_start"]
    sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else None
    rows = lab_value.l8_coverage(raw, closes, u["universe"], facts, sector_of, params=params,
                                 peer_groups_fn=peer_groups_fn, market_caps=mcaps)
    mv_block = _mv_check_block(rows, True)
    report: Dict[str, Any] = {
        **mv_block,
        "study": STUDY_FILES["l8"],
        "labels": {"treatment": "cheap", "control": "equal_weight"},
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": "d_t = cheap - equal_weight, net daily return",
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "params": asdict(params),
        "universe": _universe_block(u),
        "equal_weight_universe": _universe_block(ew_universe),
        "value_coverage": lab_value.coverage_by_year(rows),
        "value_by_sector": lab_value.coverage_by_sector(rows),
        "mv_mismatch_names": sorted({n for r in rows for n in r.get("mv_mismatch_names", ())}),
        "share_class_screen": f"FMP market-value cross-check, factor {params.mv_band:g} (l8_value.md, 2026-11-30)",
        "selection_log": built["log"],
        "sectors": _sector_coverage(u["members"], sector_of),
    }
    if t0 is None or books["equal_weight"].start is None or books["equal_weight"].start > t0:
        report["primary_read"] = {"d_t": {"reason": "unavailable: cheap never held a name from 2010, or the "
                                                    "equal-weight arm was not invested by then"},
                                  "years": None, "rho": None, "detectable_sharpe_gain": None,
                                  "sharpe_treatment": None, "sharpe_control": None,
                                  "max_drawdown_treatment": None, "max_drawdown_control": None}
        report["subperiod_2015"] = {"d_t": {}}
        return report
    report.update({
        "primary_read": compare(books["cheap"].returns, books["equal_weight"].returns, t0, seed, n_draws),
        "subperiod_2015": compare(books["cheap"].returns, books["equal_weight"].returns, sub0, seed, n_draws),
        "exploratory": {
            "gross_d_t": compare(books["cheap"].gross_returns, books["equal_weight"].gross_returns, t0, seed,
                                 n_draws),
            "cheap_vs_control": compare(books["cheap"].returns, books["control"].returns, t0, seed, n_draws),
            "fcf_yield_version": "not computed: exploratory, needs capex facts not in the cache",
            "book_to_market": "not computed: exploratory, not built in lab plan PR 4",
            "overlap_with_l3_quality": "not computed: needs L3's books, which this run does not build",
        },
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "guard_inputs": {"e_t_vs_equal_weight": equal_weight_guard_input(
            books["cheap"], books["equal_weight"], t0, guard_start, seed=seed, n_draws=n_draws)},
    })
    if gate is not None:
        report["gate"] = {arm: gate(books[arm], t0) for arm in ("cheap", "equal_weight")}
    return report


def events_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L7's coverage table, window, drops and split check. No returns."""
    lines = [f"Study {report['study']}: usable-event coverage by year (no returns computed)",
             "year   names  with event  coverage  events"]
    for r in report["events_coverage"]:
        lines.append(f"{r['year']}  {r['names']:>6}  {r['with_event']:>10}  "
                     f"{_fmt(r['coverage'], pct=True):>8}  {r['events']:>6}")
    w = report["window"]
    if w.get("start_date"):
        lines.append(f"Backtest start (80% rule, not before 2005): {w['start_date']}, "
                     f"{_fmt(w['years'], digits=1)} years; paper trading: {'yes' if w['paper'] else 'no'}"
                     + (f" ({w['reason']})" if w.get("reason") else ""))
    else:
        lines.append(f"Backtest start: none ({w.get('reason')}); paper trading: no")
    heads = ("rows", "usable") + lab_events.DROP_REASONS
    lines.append("Rows by event year: year  " + "  ".join(heads))
    for r in report["drops_by_year"]:
        lines.append(f"{r['year'] if r['year'] is not None else 'none'}  " + "  ".join(str(r[h]) for h in heads))
    checks = report["split_check"]
    undetermined = sum(1 for c in checks if c["status"] == "undetermined")
    lines.append(f"Split check: {len(checks)} splits on {len({c['symbol'] for c in checks})} names; "
                 f"{len(report['split_flagged'])} names flagged (events before the split dropped); "
                 f"{undetermined} undetermined")
    for c in checks:
        if c["flagged"] or c["status"] == "undetermined":
            lines.append(f"  {c['symbol']} {c['split_day']} factor {_fmt(c['factor'], digits=3)}: "
                         f"{c['status']} (ratio {_fmt(c['ratio'], digits=3)})")
    e = report["events"]
    lines.append(f"Events: {e['symbols_fetched']} of {e['symbols_requested']} names fetched "
                 f"({e['fetch_failed']} failed, retried next run), {e['usable']} usable of {e['rows']} rows; "
                 f"first usable event earliest {e['first_usable_event_min']}, median {e['first_usable_event_median']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def value_coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L8's E/P coverage by year and by sector. No returns."""
    heads = {"ranked": "ranked", "with_sector": "sector", "negative_ep": "neg E/P", "error": "error",
             "no_facts": "no facts", "multi_class": "multi-cls", "ifrs_no_dei_shares": "IFRS no dei",
             "no_net_income": "no NI", "stale_net_income": "stale NI", "no_shares": "no shares",
             "stale_shares": "stale sh", "no_split_data": "no split", "no_price": "no price",
             "no_mv_check": "no MV chk", "mv_mismatch": "MV mismatch", "ok": "has E/P"}
    cols = ("ranked", "with_sector", "negative_ep") + lab_value.STATUSES
    lines = [f"Study {report['study']}: E/P coverage by year (no returns computed; share of members)",
             "year  " + "  ".join(f"{heads.get(c, c):>11}" for c in cols)]
    for r in report["value_coverage"]:
        lines.append(f"{r['year']}  " + "  ".join(f"{_fmt(r[c], pct=True):>11}" for c in cols))
    lines.append("By sector (all rebalances pooled): sector, member-rebalances, ranked, multi-class, IFRS without dei")
    for r in report["value_by_sector"]:
        lines.append(f"  {r['sector']}: {r['member_rebalances']}, {_fmt(r['ranked'], pct=True)}, "
                     f"{r['multi_class']}, {r['ifrs_no_dei_shares']}")
    lines.append(f"Not ranked in this PR: {len(report['multi_class_names'])} multi-class filers, "
                 f"{len(report['ifrs_no_dei_names'])} IFRS filers without a dei share count, "
                 f"{len(report.get('mv_mismatch_names') or [])} names whose share-count market value "
                 f"disagreed with FMP's (share-class screen: {report.get('share_class_screen', 'not applied')})")
    mv_rows = report.get("mv_check_by_year") or []
    if mv_rows:
        lines.append("FMP market-value cross-check by year (point-in-time check, l8_value.md 2026-11-30, later):")
        lines.append("year  checked  mismatch  mismatch%  no_mv_check  no_mv%  median|ln|  p90|ln|")
        for r in mv_rows:
            lines.append(f"{r['year']}  {r['checked']:>7}  {r['mv_mismatch']:>8}  "
                         f"{_fmt(r['mismatch_rate'], pct=True):>9}  {r['no_mv_check']:>11}  "
                         f"{_fmt(r['no_mv_check_rate'], pct=True):>6}  {_fmt(r['median_abs_log_mv'], digits=4):>10}  "
                         f"{_fmt(r['p90_abs_log_mv'], digits=4):>7}")
    pit = report.get("pit_check")
    if pit:
        lines.append(f"Point-in-time check verdict: {pit.get('verdict')}"
                     + (f" ({'; '.join(pit.get('reasons') or [])})" if pit.get("reasons") else ""))
    s = report["sectors"]
    lines.append(f"Names ever in the universe: {s['names']}, with a sector label: {s['with_sector']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


# ---------------------------------------------------------------------------
# L9: the random-strategy lottery (validation/lab_lottery.py)
# ---------------------------------------------------------------------------

def lottery_group_windows(output_dir: Path) -> List[Dict[str, Any]]:
    """The comparison window of every real group (L1 to L8) whose backtest
    read is frozen under ``output_dir/lab_studies``. Only the window's dates
    are read, never a result. A file that cannot be read is listed with the
    reason, never skipped silently."""
    out: List[Dict[str, Any]] = []
    for name in LOTTERY_GROUP_FILES:
        path = Path(output_dir) / "lab_studies" / f"{name}_backtest.json"
        if not path.exists():
            continue
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
            start = rep.get("comparison_start")
            end = ((rep.get("primary_read") or {}).get("d_t") or {}).get("end")
            if not start:
                raise ValueError("no comparison_start")
            out.append({"group": name, "start": str(start), "end": str(end) if end else None})
        except Exception as exc:  # noqa: BLE001 -- one bad file never stops the run
            out.append({"group": name, "start": None, "end": None, "error": str(exc)})
    return out


def run_lottery_study(data: Dict[str, Any], u: Dict[str, Any], cost_model: Any, *,
                      gate: Optional[Callable[..., Dict[str, Any]]] = None, coverage_only: bool = False,
                      group_windows: Sequence[Dict[str, Any]] = (),
                      only_group_windows: bool = False) -> Dict[str, Any]:
    """L9's 20 registered strategies against ``lab/control/equal_weight``.

    With ``coverage_only`` the report holds each strategy's membership counts
    and name turnover, and no returns. Otherwise: each strategy's summary over
    the full window (from the session after the latest first fill among the 20
    and the control),
    and the null distribution, with every strategy gated on that window's own
    days, over the full window, 2015 on, and each frozen real group's own
    window. Never a verdict: L9 is a benchmark.
    """
    cal = u["calendar"]
    bars = lab_lottery.LotteryBars(
        adj_close=data["adj_close"].reindex(cal),
        raw_close=data["raw_close"].reindex(index=cal, columns=data["adj_close"].columns),
        volume=data["raw_volume"].reindex(index=cal, columns=data["adj_close"].columns),
    )
    strategies = lab_lottery.draw_strategies()
    report: Dict[str, Any] = {
        "study": STUDY_FILES["l9"],
        "benchmark_only": "L9 is never adopted; no strategy is a sleeve or a paper arm",
        "seed": lab_lottery.SEED,
        "strategies": [s.as_dict() for s in strategies],
        "control_sleeve_id": lab_price_books.EQUAL_WEIGHT_SLEEVE_ID,
        "primary": "e_t = strategy - equal_weight, net daily return; reported: the 90th percentile "
                   "of the 20 annualized mean e_t values per window",
        "universe": _universe_block(u),
    }
    if coverage_only:
        sch = lab_lottery.lottery_schedules(bars, u["universe"], strategies)
        membership = lab_lottery.membership_summary(sch["schedules"], sch["log"])
        ew_sch = lab_price_books.equal_weight_schedule(cal, u["universe"])
        membership["equal_weight"] = lab_price_books.name_turnover(ew_sch)
        report["membership"] = membership
        report["common_start"] = lottery_common_start(
            cal, [lab_price_books.from_first_holding(sch["schedules"][s.id]) for s in strategies] + [ew_sch])
        report["coverage_only"] = True
        return report
    built = lab_lottery.build_lottery_books(bars, u["universe"], cost_model, strategies=strategies,
                                            sleeve_cash=SLEEVE_CASH, trade_prices=bars.raw_close)
    books: Dict[str, lab_books.BookResult] = built["books"]
    control = books["equal_weight"]
    rbooks = {s.id: books[s.id] for s in strategies}
    t0 = built["common_start"]

    def window(label: str, start: Optional[pd.Timestamp], end: Optional[pd.Timestamp] = None) -> Dict[str, Any]:
        verdicts = None
        if gate is not None:
            # Each window is gated on its own days (the study's "same
            # statistics"), under its own report name.
            verdicts = {}
            for sid, b in rbooks.items():
                wb = b if label == "full" else replace(
                    b, name=f"{sid}_{label}", returns=b.returns.loc[:end] if end is not None else b.returns)
                verdicts[sid] = gate(wb, start)
        dist = lab_lottery.lottery_distribution(rbooks, control, start, end, gate=verdicts)
        if verdicts is not None:
            dist["gate_verdicts"] = verdicts
        return dist

    windows: Dict[str, Any] = {}
    if not only_group_windows:  # --lottery-window-for needs only the group's own window
        windows["full"] = window("full", t0)
        sub0 = max(pd.Timestamp(SUBPERIOD_START), t0) if t0 is not None else pd.Timestamp(SUBPERIOD_START)
        windows["2015+"] = window("from2015", sub0)
    skipped: List[Dict[str, Any]] = []
    for w in group_windows:
        if not w.get("start"):
            skipped.append(w)
            continue
        start = pd.Timestamp(w["start"])
        if t0 is not None:
            start = max(start, t0)
        windows[w["group"]] = window(w["group"], start, pd.Timestamp(w["end"]) if w.get("end") else None)
    report.update({
        "comparison_start": str(t0.date()) if t0 is not None else None,
        "first_fills": {k: (str(v.date()) if v is not None else None) for k, v in built["starts"].items()},
        "arms": {k: b.summary(t0) for k, b in books.items()},
        "windows": windows,
        "group_windows_skipped": skipped,
    })
    if gate is not None and "full" in windows:
        report["lottery_gate"] = windows["full"]["gate_verdicts"]
    return report


def lottery_common_start(calendar: pd.DatetimeIndex, schedules: Sequence[Mapping[Any, Any]]) -> Optional[str]:
    """L9's common start from its schedules alone (no return computed): the
    session after the latest first fill. ``simulate_book`` starts a book on
    its first scheduled fill day, so this is the ``common_start`` the read's
    books give (``lab_lottery.build_lottery_books``; a test pins the match)."""
    cal = pd.DatetimeIndex(calendar)
    firsts = []
    for sch in schedules:
        days = sorted(pd.Timestamp(d) for d in sch if pd.Timestamp(d) in cal)
        if not days:
            return None
        firsts.append(days[0])
    later = cal[cal > max(firsts)]
    return str(later[0].date()) if len(later) else None


def lottery_lines(report: Dict[str, Any]) -> List[str]:
    """L9's terminal read: membership only with ``--coverage-only``, else the
    distribution per window. Never an adopt or drop verdict."""
    lines = [f"Study {report['study']}: the luck benchmark (never adopted, never a sleeve)"]
    if report.get("coverage_only"):
        lines[0] = f"Study {report['study']}: membership and turnover (no returns computed)"
        for s in report["strategies"]:
            m = report["membership"][s["id"]]
            lines.append(
                f"{s['id']} {s['factor']} L={s['lookback']} {s['direction']} H={s['hold']} N={s['top_n']}: "
                f"{m['fills']} fills from {m['first_signal_day'] or 'unavailable'}, "
                f"{_fmt(m['mean_names_held'], digits=1)} names held on average, "
                f"{_fmt(m['mean_name_turnover_per_fill'], pct=True)} replaced per fill")
        ew = report["membership"]["equal_weight"]
        lines.append(f"equal_weight: {ew['fills']} fills, {_fmt(ew['mean_names_held'], digits=1)} names held on average")
    else:
        lines.append(f"Full window from {report.get('comparison_start') or 'unavailable'} "
                     "(the session after the latest first fill among the 20 and the control)")
        for label, w in report["windows"].items():
            e = w["statistics"]["e_t_mean_annualized"]
            sh = w["statistics"]["sharpe"]
            g = w.get("gate")
            gate_txt = (f"; gate passed by {g['passed']} of {len(w['strategies'])}"
                        f" ({g['did_not_run']} did not run)") if g else ""
            lines.append(
                f"{label} ({w['start'] or 'start'} to {w['end'] or 'end'}): mean e_t median "
                f"{_fmt(e['median'], pct=True)}, 90th percentile {_fmt(e['p90'], pct=True)} a year "
                f"(n={e['n']}); net Sharpe median {_fmt(sh['median'], digits=2)}, 90th percentile "
                f"{_fmt(sh['p90'], digits=2)}{gate_txt}")
        for w in report.get("group_windows_skipped") or []:
            lines.append(f"{w['group']}: frozen read not usable for a window ({w.get('error')})")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def _fmt(value: Any, pct: bool = False, digits: int = 3) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "unavailable"
    if pct:
        return f"{100.0 * float(value):.2f}%"
    return f"{float(value):.{digits}f}"


def summary_lines(report: Dict[str, Any]) -> List[str]:
    """A short plain-text read for the terminal."""
    if report.get("study") == STUDY_FILES["l9"]:
        return lottery_lines(report)
    if report.get("coverage_only"):
        if "events_coverage" in report:
            return events_coverage_lines(report)
        if "value_coverage" in report:
            return value_coverage_lines(report)
        return membership_lines(report) if "membership" in report else coverage_lines(report)
    trt, ctl = report["labels"]["treatment"], report["labels"]["control"]
    p = report["primary_read"]
    d = p["d_t"]
    lines = [
        f"Study {report['study']}: backtest read (dry run unless frozen)",
        f"Comparison window: {d.get('start')} to {d.get('end')} ({_fmt(p['years'], digits=1)} years, n={d.get('n')})",
        f"Primary d_t ({trt} - {ctl}): {_fmt(d.get('mean_annualized'), pct=True)} a year, "
        f"one-sided p = {_fmt(d.get('p_better'), digits=4)} "
        f"(90% interval {_fmt(d.get('ci90_low_annualized'), pct=True)} to {_fmt(d.get('ci90_high_annualized'), pct=True)})",
        f"Arms' correlation rho = {_fmt(p['rho'])}; this backtest detects a Sharpe gain of about "
        f"{_fmt(p['detectable_sharpe_gain'], digits=2)} with 80% power",
        f"Sharpe {ctl} {_fmt(p['sharpe_control'], digits=2)}, {trt} {_fmt(p['sharpe_treatment'], digits=2)}; "
        f"max drawdown {ctl} {_fmt(p['max_drawdown_control'], pct=True)}, {trt} {_fmt(p['max_drawdown_treatment'], pct=True)}",
    ]
    s = report["subperiod_2015"]["d_t"]
    lines.append(
        f"2015+ check: d_t {_fmt(s.get('mean_annualized'), pct=True)} a year, one-sided p = {_fmt(s.get('p_better'), digits=4)}"
    )
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    for arm, g in (report.get("gate") or {}).items():
        if "error" in g:
            lines.append(f"Gate {arm}: did not run ({g['error']})")
        else:
            rel = g.get("drawdown_relative_pass")
            rel_txt = (f"window DD {_fmt(g.get('drawdown_window'), pct=True)} vs SPY "
                       f"{_fmt(g.get('benchmark_drawdown'), pct=True)}: {'within' if rel else 'beyond'} 15 points"
                       if rel is not None else f"relative leg not measured ({g.get('drawdown_relative_reason')})")
            lines.append(
                f"Gate {arm}: {'PASS' if g.get('deployable') else 'FAIL'} on DSR, Sharpe and max drawdown "
                f"(Sharpe {_fmt(g.get('sharpe'), digits=2)}, DSR {_fmt(g.get('dsr'))}, "
                f"max DD {_fmt(g.get('max_drawdown'), pct=True)} [below 30%: "
                f"{'yes' if g.get('drawdown_absolute_pass') else 'no'}; {rel_txt}]; "
                f"PBO not measurable with one configuration)"
            )
    guards = report.get("guards")
    if isinstance(guards, dict) and "error" in guards:
        lines.append(f"Multiple-testing guard: did not run ({guards['error']})")
    elif isinstance(guards, dict):
        lines.extend(lab_guards.guard_lines(guards, only=report["study"]))
    return lines


def membership_lines(report: Dict[str, Any]) -> List[str]:
    """L5's or L6's membership counts and name turnover. No returns."""
    trt = report["labels"]["treatment"]
    lines = [f"Study {report['study']}: membership and turnover (no returns computed)"]
    for arm in (trt, "equal_weight"):
        m = report["membership"][arm]
        lines.append(
            f"{arm}: {m['fills']} fills, {_fmt(m['mean_names_held'], digits=1)} names held on average "
            f"(fewest {m['min_names_held'] if m['min_names_held'] is not None else 'unavailable'}), "
            f"{_fmt(m['mean_name_turnover_per_fill'], pct=True)} of names replaced per fill")
    by = report["membership"]["by_signal"]
    ranked = [r["ranked"] for r in by]
    if ranked:
        lines.append(f"{trt}: names ranked per signal {min(ranked)} to {max(ranked)} over {len(ranked)} signals")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def coverage_lines(report: Dict[str, Any]) -> List[str]:
    """L3's input coverage by year: the share of universe members that had
    each input, averaged over the year's rebalances. No returns."""
    cols = ("in_sector_group",) + lab_quality.QUALITY_INPUTS + lab_quality.MULTIFACTOR_INPUTS + ("quality_ranked",)
    heads = ("sector", "gross prof", "accruals", "leverage", "eps vol", "low vol", "size", "ranked")
    lines = [
        f"Study {report['study']}: input coverage by year (no returns computed)",
        "year  " + "  ".join(f"{h:>10}" for h in heads),
    ]
    for row in report["coverage_by_year"]:
        lines.append(f"{row['year']}  " + "  ".join(f"{_fmt(row[c], pct=True):>10}" for c in cols))
    mv_rows = report.get("mv_check_by_year") or []
    if mv_rows:
        lines.append("FMP market-value cross-check by year (point-in-time check, l8_value.md 2026-11-30, later):")
        lines.append("year  checked  mismatch  mismatch%  no_mv_check  no_mv%  median|ln|  p90|ln|")
        for r in mv_rows:
            lines.append(f"{r['year']}  {r['checked']:>7}  {r['mv_mismatch']:>8}  "
                         f"{_fmt(r['mismatch_rate'], pct=True):>9}  {r['no_mv_check']:>11}  "
                         f"{_fmt(r['no_mv_check_rate'], pct=True):>6}  {_fmt(r['median_abs_log_mv'], digits=4):>10}  "
                         f"{_fmt(r['p90_abs_log_mv'], digits=4):>7}")
    pit = report.get("pit_check")
    if pit:
        lines.append(f"Point-in-time check verdict: {pit.get('verdict')}"
                     + (f" ({'; '.join(pit.get('reasons') or [])})" if pit.get("reasons") else ""))
    s = report["sectors"]
    lines.append(f"Names ever in the universe: {s['names']}, with a sector label: {s['with_sector']}")
    u = report["universe"]
    lines.append(f"Universe: {u['rebalances']} rebalances, {u['short_rebalances']} short of {u['rule']['size']} (smallest {u['min_size']})")
    lines.extend(_data_lines(report))
    return lines


def _data_lines(report: Dict[str, Any]) -> List[str]:
    """The bars' date range, so a read made from a cache says which days it saw."""
    d = report.get("data") or {}
    if not d.get("end"):
        return []
    return [f"Bars: {d.get('start')} to {d.get('end')}"]


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (pd.Timestamp, date)):
        return obj.isoformat()[:10]
    return obj


def freeze(report: Dict[str, Any], path: Path) -> Path:
    """Write the read once. Refuses to overwrite: a frozen read stays frozen.
    Written to a unique temp file and hard-linked into place, which fails if
    the file exists, so two concurrent freezes can never replace each other
    (review lr012; the scheduler's ``write_once`` does the same)."""
    from execution import lab_files

    path = Path(path)
    if path.exists() or not lab_files.write_once(path, json.dumps(_jsonable(report), indent=2, sort_keys=True)):
        raise FileExistsError(f"{path} already exists; a frozen read is never rewritten")
    return path


def _refuse_freeze(study: str, fetch_block: Mapping[str, Mapping[str, Any]], as_json: bool) -> bool:
    """Operator decision 4(a), 2026-11-30: an L7 or L8 read is never frozen on
    a partial fetch. True (refused: nothing written, no return computed) when
    any member's fetch failed; the scheduler logs the refusal and retries."""
    failed = {k: v["failed"] for k, v in fetch_block.items() if v.get("failed")}
    if not failed:
        return False
    detail = "; ".join(f"{k}: {n} of {fetch_block[k]['requested']} failed" for k, n in failed.items())
    if as_json:
        print(json.dumps(_jsonable({"study": STUDY_FILES[study], "freeze_refused": True,
                                    "reason": "a member's vendor fetch failed", "fetch": dict(fetch_block)}),
                         indent=2, sort_keys=True))
    print(f"--freeze refused for {STUDY_FILES[study]}: {detail}. Nothing written, no return computed; "
          "retried on the next run.", file=sys.stderr)
    return True


def _refuse_freeze_pit(study: str, pit: Any, as_json: bool, *, accept_coverage: bool = False,
                       mv_by_year: Any = None) -> Optional[int]:
    """Operator decisions, 2026-12-02: L8's read is never frozen unless its
    point-in-time check passed. ``pass`` -> None (freeze). ``abort`` ->
    ``PIT_ABORT_EXIT``, never overridden. ``bring_to_operator`` ->
    ``PIT_REVIEW_EXIT`` unless the operator released it (``accept_coverage``).
    ``unmeasurable``, a missing check or any unknown verdict ->
    ``FREEZE_REFUSED_EXIT`` (fail closed). Thresholds are the registered
    ``lab_value.PIT_*``, unchanged."""
    pit_d = pit if isinstance(pit, Mapping) else {}
    verdict = pit_d.get("verdict")
    if verdict == "pass" or (verdict == "bring_to_operator" and accept_coverage):
        return None
    reasons = [str(r) for r in (pit_d.get("reasons") or [])]
    if verdict == "abort":
        code, why, tail = PIT_ABORT_EXIT, "point-in-time check aborted", "not retried automatically"
    elif verdict == "bring_to_operator":
        code, why, tail = (PIT_REVIEW_EXIT, "point-in-time check flagged thin market-value coverage",
                           "held until the operator releases it")
    else:
        code, why, tail = FREEZE_REFUSED_EXIT, "point-in-time check unavailable", "retried on the next run"
        verdict = verdict if isinstance(verdict, str) else "missing"
    detail = f"verdict {verdict}" + (": " + "; ".join(reasons) if reasons else "")
    if as_json:
        print(json.dumps(_jsonable({"study": STUDY_FILES[study], "freeze_refused": True, "reason": why,
                                    "pit_check": {"verdict": verdict, "reasons": reasons},
                                    "mv_check_by_year": mv_by_year or []}),
                         indent=2, sort_keys=True))
    print(f"--freeze refused for {STUDY_FILES[study]}: {why} ({detail}). Nothing written, no return or gate "
          f"computed; {tail}.", file=sys.stderr)
    return code


def write_mv_table(report: Mapping[str, Any], path: Path) -> None:
    """The L8 market-value cross-check by year as CSV, plus the verdict line."""
    import csv
    import io

    cols = ("year", "rebalances", "checked", "mv_mismatch", "mismatch_rate", "no_mv_check", "no_mv_check_rate",
            "median_abs_log_mv", "p90_abs_log_mv", "n_ratios")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in report.get("mv_check_by_year") or []:
        w.writerow([r.get(c) for c in cols])
    pit = report.get("pit_check") or {}
    w.writerow([])
    w.writerow(["verdict", pit.get("verdict"), "early_median", pit.get("early_median"), "late_median",
                pit.get("late_median")])
    for reason in pit.get("reasons") or []:
        w.writerow(["reason", reason])
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(buf.getvalue(), encoding="utf-8")


def default_output_dir() -> Path:
    try:
        from settings import settings

        if getattr(settings, "OUTPUT_DIR", None):
            return Path(settings.OUTPUT_DIR)
    except Exception:  # noqa: BLE001 -- settings problems fall back to ./output
        pass
    return Path("output")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_date(text: str) -> str:
    return pd.Timestamp(text).strftime("%Y-%m-%d")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lab_backtest",
        description="Run a paper lab study's pre-registered backtest and print its read (dry run unless --freeze).",
    )
    p.add_argument("--study", choices=STUDIES, required=True)
    p.add_argument("--start", type=_parse_date, default=None,
                   help="first day of data (default: 2009-01-01 for l3 and l8, 2004-01-01 for l7, "
                        "2005-01-01 for the others)")
    p.add_argument("--end", type=_parse_date, default=None,
                   help="last day of bars (default today; with --bars-cache, the cached bars' end)")
    p.add_argument("--db", type=Path, default=None, help="local database (opened read-only)")
    p.add_argument("--candidates-file", type=Path, default=None, help="symbols to consider, instead of price_bars")
    p.add_argument("--exclude-file", type=Path, default=DEFAULT_EXCLUDE_FILE)
    p.add_argument("--bars-cache", type=Path, default=None, help="pickle to reuse fetched bars across runs")
    p.add_argument("--output-dir", type=Path, default=None)
    p.add_argument("--no-gate", action="store_true", help="skip the harness gate (faster look at d_t)")
    p.add_argument("--accept-pit-coverage", action="store_true",
                   help="L8 --freeze only: accept a bring_to_operator PIT verdict (the operator's release); "
                        "never overrides abort, unmeasurable or a missing check")
    p.add_argument("--freeze", action="store_true", help="save the read; refuses if one was saved already")
    p.add_argument("--json", action="store_true", help="print the whole read as JSON")
    p.add_argument("--facts-cache", type=Path, default=None,
                   help="l3, l8: pickle to reuse EDGAR facts across runs (one file per study)")
    p.add_argument("--events-cache", type=Path, default=None,
                   help="l7: pickle to reuse FMP /earnings rows across runs (never the earnings_events table)")
    p.add_argument("--mcap-cache", type=Path, default=None,
                   help="l8: pickle to reuse FMP daily market values (the share-class screen) across runs")
    p.add_argument("--coverage-only", action="store_true",
                   help="l3: print each input's coverage by year; l5, l6, l9: print each arm's membership "
                        "counts and name turnover; l7: usable-event coverage and the backtest window; "
                        "l8: E/P coverage by year and sector. Stops before any return is computed")
    p.add_argument("--guard-window-start", type=_parse_date, default=None, metavar="YYYY-MM-DD",
                   help=("L9's common start (from L9's frozen coverage): guard B's e_t against "
                         "lab/control/equal_weight is computed from the later of this and the read's "
                         "comparison start, the window L9's lottery uses"))
    p.add_argument("--lottery-window-for", default=None, metavar="GROUP_FILE",
                   help=("--study l9 only: compute L9's distribution over one frozen group's window "
                         "(e.g. l5_short_term_reversal), for a group frozen after L9's own read "
                         "(l9_random_lottery.md item 14). Never frozen by this script."))
    p.add_argument("--coverage-table", type=Path, default=None, metavar="CSV",
                   help=("l8 with --coverage-only: also write the FMP market-value cross-check by year "
                         "(the point-in-time check of l8_value.md, 2026-11-30) to this CSV file"))
    p.add_argument("--n-draws", type=int, default=lab_stats.DEFAULT_N_DRAWS, help=argparse.SUPPRESS)
    return p


def main(argv: Optional[Sequence[str]] = None, *, fetch: Optional[BarsFetcher] = None,
         harness_cls: Any = None, cost_model: Any = None, facts_fetch: Optional[FactsFetcher] = None,
         sector_of: Optional[Dict[str, str]] = None, peer_groups_fn: Optional[Callable[..., Any]] = None,
         events_fetch: Optional[EventsFetcher] = None, value_facts_fetch: Optional[ValueFactsFetcher] = None,
         mcap_fetch: Optional[MarketCapFetcher] = None) -> int:
    args = build_parser().parse_args(argv)
    args.start = args.start or DEFAULT_STARTS[args.study]
    end_given = args.end is not None
    if not end_given:
        args.end = date.today().isoformat()
    if args.coverage_only and args.study not in COVERAGE_STUDIES:
        print(f"--coverage-only is for --study {', '.join(COVERAGE_STUDIES)}", file=sys.stderr)
        return 1
    if args.coverage_only and args.freeze:
        print("--coverage-only prints coverage; it has no read to freeze", file=sys.stderr)
        return 1
    if args.study in COVERAGE_ONLY_STUDIES and not args.coverage_only:
        print(f"--study {args.study}: the return books are not built yet (lab plan PR 4); "
              "only --coverage-only runs", file=sys.stderr)
        return 1
    if args.start >= args.end:
        print("--start must be before --end", file=sys.stderr)
        return 1
    if args.lottery_window_for is not None:
        if args.study != "l9" or args.freeze or args.coverage_only:
            print("--lottery-window-for is for --study l9, without --freeze or --coverage-only",
                  file=sys.stderr)
            return 1
        if args.lottery_window_for not in LOTTERY_GROUP_FILES:
            print(f"--lottery-window-for must be one of {', '.join(LOTTERY_GROUP_FILES)}", file=sys.stderr)
            return 1
    if args.freeze and args.n_draws != lab_stats.DEFAULT_N_DRAWS:
        print("a frozen read must use the registered 10,000 draws", file=sys.stderr)
        return 1
    if args.freeze and args.study in FETCHED_INPUTS:
        # Review lr011: a frozen read is never re-run, so one with no gate or on a
        # non-registered data window could never be repaired.
        if args.no_gate:
            print("a frozen read must be gated: --freeze with --no-gate is refused", file=sys.stderr)
            return 1
        if args.start != DEFAULT_STARTS[args.study]:
            print(f"a frozen read uses the registered data start {DEFAULT_STARTS[args.study]}, "
                  f"not {args.start}", file=sys.stderr)
            return 1
    if args.coverage_table is not None and not (args.study == "l8" and args.coverage_only):
        print("--coverage-table is for --study l8 --coverage-only", file=sys.stderr)
        return 1
    guard_start = pd.Timestamp(args.guard_window_start) if args.guard_window_start else None
    if guard_start is not None and (args.study == "l9" or args.coverage_only):
        print("--guard-window-start is for a group's read, not L9 or --coverage-only", file=sys.stderr)
        return 1
    output_dir = args.output_dir or default_output_dir()
    frozen_path = output_dir / "lab_studies" / f"{STUDY_FILES[args.study]}_backtest.json"
    if args.freeze and frozen_path.exists():
        print(frozen_path.read_text(encoding="utf-8"))
        print(f"{frozen_path} is already frozen; printed it instead of re-running.", file=sys.stderr)
        return 0
    fetch_block: Optional[Dict[str, Any]] = None
    try:
        db_path = args.db or default_db_path()
        conn = connect_readonly(db_path)
        try:
            candidates = read_candidates_file(args.candidates_file) if args.candidates_file else read_candidates(conn)
            vix = read_vix(conn)
            exclusions, ex_sha = read_exclusions(args.exclude_file)
            symbols = sorted((set(candidates) - exclusions) | {CALENDAR_SYMBOL})
            fundamentals = read_fundamentals(conn, symbols) if args.study == "l3" else {}
        finally:
            conn.close()
        data = load_bars(symbols, args.start, args.end, fetch or fmp_fetch_bars, args.bars_cache,
                         match_end=end_given)
        args.end = data.get("end") or args.end
        if cost_model is None:
            from execution.cost_model import TieredCostModel

            cost_model = TieredCostModel()
        gate = None
        if not args.no_gate:
            reports_dir = output_dir / "lab_studies" / "harness"

            # SPY's daily return (the calendar series every run loads): the
            # relative drawdown leg's benchmark. Missing SPY -> None -> only the
            # absolute leg counts (fail closed).
            adj = data.get("adj_close")
            spy_ret = (adj[CALENDAR_SYMBOL].dropna().pct_change().dropna()
                       if isinstance(adj, pd.DataFrame) and CALENDAR_SYMBOL in adj.columns else None)

            def gate(book, start):  # noqa: E306
                return gate_book(book, start, args.study, reports_dir, harness_cls=harness_cls,
                                 benchmark=spy_ret)
        if args.study == "l1":
            report = run_l1(data, vix, exclusions, ex_sha, cost_model,
                            n_draws=args.n_draws, gate=gate,
                            ew_universe=price_universe(data, exclusions, ex_sha), guard_start=guard_start)
        elif args.study == "l7":
            u = price_universe(data, exclusions, ex_sha)
            events = load_symbol_cache(u["members"], events_fetch or fmp_fetch_events, args.events_cache,
                                       kind="fmp_earnings_rows", as_of=args.end,
                                       keep=lambda rows: rows is not None)
            fetch_block = {"events": fetch_failures(events, u["members"])}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            if args.coverage_only:
                report = run_l7_coverage(data, u, events)
            else:
                report = run_l7(data, u, events, cost_model, n_draws=args.n_draws, gate=gate,
                                guard_start=guard_start)
        elif args.study == "l8":
            u = l8_universe(data, exclusions, ex_sha)
            facts = load_symbol_cache(u["members"], value_facts_fetch or edgar_fetch_value_facts,
                                      args.facts_cache, kind="edgar_l8_value_facts", as_of=args.end,
                                      keep=bool)
            mfetch = mcap_fetch or fmp_fetch_market_caps
            mcaps = load_symbol_cache(u["members"], lambda sym: mfetch(sym, args.start, args.end),
                                      args.mcap_cache, kind="fmp_market_caps", as_of=args.end,
                                      keep=lambda rows: rows is not None)
            fetch_block = {"facts": fetch_failures(facts, u["members"]),
                           "market_caps": fetch_failures(mcaps, u["members"])}
            if args.freeze and _refuse_freeze(args.study, fetch_block, args.json):
                return FREEZE_REFUSED_EXIT
            sectors = sector_of if sector_of is not None else default_sector_map()
            if args.freeze:
                # 2026-12-02: the PIT check gates the freeze, before any book or gate is computed.
                pit_report = run_l8_coverage(data, u, facts, sectors, peer_groups_fn=peer_groups_fn,
                                             market_caps=mcaps)
                pit_code = _refuse_freeze_pit(args.study, pit_report.get("pit_check"), args.json,
                                              accept_coverage=args.accept_pit_coverage,
                                              mv_by_year=pit_report.get("mv_check_by_year"))
                if pit_code is not None:
                    return pit_code
            if args.coverage_only:
                report = run_l8_coverage(data, u, facts, sectors, peer_groups_fn=peer_groups_fn,
                                         market_caps=mcaps)
            else:
                report = run_l8(data, u, price_universe(data, exclusions, ex_sha), facts, mcaps, sectors,
                                cost_model, n_draws=args.n_draws, gate=gate, peer_groups_fn=peer_groups_fn,
                                guard_start=guard_start)
        elif args.study == "l9":
            u = price_universe(data, exclusions, ex_sha)
            group_windows = lottery_group_windows(output_dir)
            if args.lottery_window_for is not None:
                group_windows = [w for w in group_windows if w["group"] == args.lottery_window_for]
                if not group_windows:
                    print(f"{args.lottery_window_for} has no frozen read, so it has no window yet",
                          file=sys.stderr)
                    return 1
            # Guard B needs only the window's e_t distribution, never a gate
            # verdict, so a --lottery-window-for run gates nothing (batch review #9).
            report = run_lottery_study(data, u, cost_model,
                                       gate=None if (args.coverage_only or args.lottery_window_for) else gate,
                                       coverage_only=args.coverage_only,
                                       group_windows=group_windows,
                                       only_group_windows=args.lottery_window_for is not None)
        elif args.study in PRICE_STUDIES:
            u = price_universe(data, exclusions, ex_sha)
            report = run_price_study(args.study, data, u, cost_model, n_draws=args.n_draws,
                                     gate=None if args.coverage_only else gate,
                                     coverage_only=args.coverage_only, guard_start=guard_start)
        else:
            u = l3_universe(data, exclusions, ex_sha)
            facts = load_edgar_facts(u["members"], facts_fetch or edgar_fetch_facts, args.facts_cache,
                                     as_of=args.end)
            report = run_l3(data, u, facts, fundamentals,
                            sector_of if sector_of is not None else default_sector_map(), cost_model,
                            n_draws=args.n_draws, gate=None if args.coverage_only else gate,
                            coverage_only=args.coverage_only, peer_groups_fn=peer_groups_fn,
                            ew_universe=None if args.coverage_only else price_universe(data, exclusions, ex_sha),
                            guard_start=guard_start)
            report["l3_inputs"] = {
                "edgar_symbols_with_rows": int(sum(1 for f in facts.values() if f is not None and not f.empty)),
                "fundamentals_symbols": int(len(fundamentals)),
            }
        if fetch_block is not None:
            report["fetch"] = fetch_block
        report["data"] = {
            "start": args.start,
            "end": args.end,
            "symbols_requested": data["requested"],
            "symbols_with_return_bars": data["fetched_returns"],
            "symbols_with_universe_bars": data["fetched_universe"],
            "vix_days": int(len(vix)),
            "candidates_source": str(args.candidates_file) if args.candidates_file else "price_bars",
            "survivorship": "candidates are symbols that exist today; see lab_README.md rule 1",
        }
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error
        logger.error("lab backtest failed: %s", exc, exc_info=True)
        print(f"lab backtest failed: {exc}", file=sys.stderr)
        return 1

    if not report.get("coverage_only") and report.get("study") in lab_guards.GUARD_GROUP_FILES:
        # lab_README.md guard (2026-11-25): Holm is re-run whenever a read is
        # frozen and kept with it; both guards are printed beside every read.
        try:
            report["guards"] = lab_guards.guard_report(output_dir, current=(report["study"], report))
        except Exception as exc:  # noqa: BLE001 -- a guard problem never hides the read
            report["guards"] = {"error": str(exc)}
    if args.json:
        print(json.dumps(_jsonable(report), indent=2, sort_keys=True))
    else:
        print("\n".join(summary_lines(report)))
    if report.get("coverage_only"):
        if args.coverage_table is not None:
            write_mv_table(report, args.coverage_table)
            print(f"Market-value cross-check by year written to {args.coverage_table}", file=sys.stderr)
        return 2 if report["universe"]["short_rebalances"] > 0 else 0
    if args.freeze:
        print(f"Frozen read saved to {freeze(report, frozen_path)}")
    gate_problem = any(not g.get("deployable") for g in (report.get("gate") or {}).values()
                       if isinstance(g, dict))
    short = report["universe"]["short_rebalances"] > 0
    return 2 if (gate_problem or short) else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
