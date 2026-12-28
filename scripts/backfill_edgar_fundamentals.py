"""CLI backfill script that pulls point-in-time historical fundamentals from SEC EDGAR (via data/edgar_fundamentals.py) for a ticker universe and persists them into the HistoricalStore fundamentals history."""

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Dict, Optional, Sequence

import pandas as pd

# Repo-root import shim so `python scripts/backfill_edgar_fundamentals.py` works
# from anywhere — WITHOUT it, direct-path invocation (what deploy/crontab.txt and
# the trigger_edgar_backfill MCP tool both use) dies with
# `ModuleNotFoundError: No module named 'data'` because `python scripts/x.py`
# puts scripts/ on sys.path[0], not the repo root. Mirrors scripts/retrain_models.py.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Venv re-exec + .env loading -- must run before any third-party/project
# import below (see scripts/_bootstrap.py's module docstring for why).
from scripts._bootstrap import bootstrap  # noqa: E402
bootstrap()

from data import edgar_disk_cache, edgar_fundamentals, eod_bar_store  # noqa: E402
from data.historical_store import HistoricalStore  # noqa: E402
from data.portfolio_sync import resolve_universe  # noqa: E402
from settings import settings  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ``_process_one`` reasons meaning "SEC has nothing for this ticker", not "the
# run broke": no CIK (ETFs, most foreign ADRs) or no companyfacts payload (e.g.
# a 20-F filer with no us-gaap/dei facts). The run summary reports these apart
# from real errors -- counting them as "errored" made a clean nightly run look
# like 5 failures (overnight 2026-12-08: DIV, NTDOY, SDIV, SRET, IBN).
# Only a definite answer counts: the ticker missing from a loaded ticker map,
# or HTTP 404 for companyfacts. A map that could not be loaded
# (``cik_lookup_failed``) or a timeout/5xx (``facts_fetch_failed``) is an error,
# so a run that fetched nothing never reads as clean (batch review 27 br001).
NO_SEC_DATA_REASONS = frozenset({"no_cik", "no_facts"})

# A price older than this many calendar days is not "the price on the report
# date" (a halted or delisted name): the ratio is blank instead.
MAX_PRICE_AGE_DAYS = 10


@dataclass(frozen=True)
class TradedCloses:
    """One symbol's closes AS TRADED (no split or dividend adjustment), known
    for every session in ``[start, through]``.

    Share counts, EPS and book value come from the filing, so they are in the
    share units of their day. Only the price of that day pairs with them: an
    adjusted close is scaled down for every later dividend and split, which
    understated KO's Feb 2015 market value by 31% and AAPL's by 78%
    (docs/known_issues/edgar_adjusted_price_ratios_2026_12.md).
    """

    start: str
    through: str
    closes: pd.Series = field(default_factory=lambda: pd.Series(dtype="float64"))

    def covers(self, day: str) -> bool:
        return self.start <= day <= self.through

    def price_on(self, day: str) -> float:
        """The latest close on or before ``day``; NaN when it is outside the
        covered window, before the first bar, or older than ``MAX_PRICE_AGE_DAYS``."""
        if self.closes.empty or not self.covers(day):
            return float("nan")
        past = self.closes[self.closes.index <= pd.Timestamp(day)]
        if past.empty or (pd.Timestamp(day) - past.index[-1]).days > MAX_PRICE_AGE_DAYS:
            return float("nan")
        return float(past.iloc[-1])


def load_traded_closes(tickers: Sequence[str], since: str) -> Dict[str, TradedCloses]:
    """As-traded closes per ticker from the shared FMP bar store
    (``data/eod_bar_store.py``), topped up by one admitted job.

    When the job is refused (outside bulk hours, over budget) or a symbol's
    fetch fails, what the store already holds is read offline and ``through``
    says how far it reaches. A ticker with nothing stored is absent from the
    result. There is no fallback to an adjusted price. Never raises.
    """
    variant = eod_bar_store.UNIVERSE_VARIANT
    start = (date.fromisoformat(since) - timedelta(days=MAX_PRICE_AGE_DAYS)).isoformat()
    out: Dict[str, TradedCloses] = {}
    try:
        res = eod_bar_store.load_frames(
            "backfill_edgar_fundamentals", list(tickers), variant, start, date.today().isoformat())
        frames, unavailable, through = res.frames, res.unavailable, res.served_through
    except Exception as exc:  # noqa: BLE001 - prices missing must not stop the EPS/margin rows
        logger.warning("As-traded price job failed: %s", exc)
        frames, unavailable, through = {}, {}, None

    for ticker in tickers:
        sym = str(ticker).strip().upper()
        try:
            if through is not None and sym not in unavailable:
                # In neither dict: FMP answered and has no bar in the window.
                frame = frames.get(sym)
                closes = frame["Close"].dropna() if frame is not None else pd.Series(dtype="float64")
                out[ticker] = TradedCloses(start, through, closes)
                continue
            if not eod_bar_store.store_enabled():
                continue
            store = eod_bar_store.get_store()
            cov = store.coverage(variant, sym)
            if cov is None or not cov.checked_through or not cov.covered_from:
                continue
            frame = store.read(sym, variant, start, cov.checked_through)
            # Dates before the first bar are settled only if FMP said there is nothing older.
            known_from = start if cov.exhausted_for(start) else max(start, cov.covered_from)
            out[ticker] = TradedCloses(known_from, cov.checked_through,
                                       frame["Close"].dropna())
        except Exception as exc:  # noqa: BLE001 - per-ticker dead letter
            logger.warning("As-traded prices for %s unavailable: %s", ticker, exc)
    missing = sorted(t for t in tickers if t not in out or out[t].closes.empty)
    if missing:
        logger.warning(
            "No as-traded prices for %d ticker(s): %s. Their price ratios stay blank "
            "(--recompute leaves their stored rows alone); run again in bulk hours "
            "(20:00-04:00 ET) to download them.", len(missing), ", ".join(missing))
    return out


def get_all_filed_dates(facts: dict, since: str) -> list[str]:
    """Extract all unique filed dates since the cutoff, from the SAME namespaces
    ``edgar_fundamentals.extract_shares``/``compute_pit_ratios`` actually read
    (``edgar_fundamentals.FUNDAMENTALS_NAMESPACES`` -- ``dei`` + ``us-gaap``).

    Deliberately NOT every namespace in the payload: ``companyfacts`` can carry
    filer-specific extension namespaces (e.g. the ``ffd`` fee-tagging namespace
    JPMorgan Chase's near-daily Rule 424(b)(2) structured-note pricing
    supplements populate) that carry no fundamentals data at all. Scanning
    those inflated JPM's PIT fundamentals row count to ~3x every comparable
    ticker's (one spurious "report date" per pricing supplement) before this
    fix -- see ``FUNDAMENTALS_NAMESPACES``'s docstring for the full story.
    """
    dates = set()
    for ns_name, namespace in facts.get("facts", {}).items():
        if ns_name not in edgar_fundamentals.FUNDAMENTALS_NAMESPACES:
            continue
        for fact in namespace.values():
            for unit_arr in fact.get("units", {}).values():
                for point in unit_arr:
                    filed = point.get("filed")
                    if filed and filed >= since:
                        dates.add(filed)
    return sorted(list(dates))

def _process_one(symbol: str, store: HistoricalStore, since: str, recompute: bool = False,
                 prices: Optional[Dict[str, TradedCloses]] = None):
    """Fetch → compute → upsert one symbol's PIT fundamentals.

    Returns a small summary tuple ``(symbol, n_written, n_skipped, error)`` and
    NEVER raises — an exception escaping into ``ThreadPoolExecutor.map`` would
    abort the entire batch at the first bad ticker, re-introducing the very
    dead-letter regression the per-symbol try/except exists to prevent. The
    returned tuple stays tiny on purpose: ``pool.map`` retains all N results, so
    returning the parsed (50–150 MB) facts dict would blow up memory at scale.

    ``prices`` is :func:`load_traded_closes`' result. A report date outside a
    symbol's covered window gets a row with blank price ratios, and the
    "already processed" marker is withheld so the next run fills them in.
    ``recompute`` never blanks a stored row: it leaves alone every stored date
    outside the covered window, and a symbol with no as-traded prices at all.
    """
    try:
        traded = (prices or {}).get(symbol)
        logger.info("Processing %s...", symbol)
        cik, map_loaded = edgar_fundamentals.get_cik_status(symbol)
        if not cik:
            if not map_loaded:
                logger.warning("SEC ticker map unavailable; CIK lookup failed for %s.", symbol)
                return (symbol, 0, 0, "cik_lookup_failed")
            logger.warning("Could not resolve CIK for %s, skipping.", symbol)
            return (symbol, 0, 0, "no_cik")

        # Companyfacts only change when the company files, so the 50-150 MB
        # download is skipped when the company's newest relevant filing is the
        # one the last successful run of this ticker already processed (same or
        # a wider --since). The marker is read BEFORE the download so a filing
        # that lands mid-run is picked up next time; an unreadable marker (SEC
        # down) just downloads, as before. ``--recompute`` never skips.
        marker = edgar_fundamentals.current_filing_marker(
            cik, edgar_disk_cache.SUBMISSIONS_SENTIMENT_TTL_SECONDS,
        )
        prior_state = edgar_disk_cache.read_backfill_state(symbol)
        if (not recompute and marker is not None and prior_state is not None
                and prior_state["filing_marker"] == marker
                and prior_state["since"] <= since):
            logger.info(
                "No new filing for %s since the last backfill (%s); skipping the "
                "companyfacts download.", symbol, marker or "no filings",
            )
            return (symbol, 0, 0, None)

        facts, not_found = edgar_fundamentals.fetch_companyfacts_status(cik)
        if not facts:
            if not not_found:
                logger.warning("Companyfacts fetch failed for %s (CIK %s).", symbol, cik)
                return (symbol, 0, 0, "facts_fetch_failed")
            logger.warning("No facts returned for %s (CIK %s), skipping.", symbol, cik)
            return (symbol, 0, 0, "no_facts")

        # Empty closes: the vendor answered and has no bars (renamed, delisted).
        if recompute and (traded is None or traded.closes.empty):
            logger.warning("No as-traded prices for %s; its stored rows are left alone.", symbol)
            return (symbol, 0, 0, "no_traded_prices")

        filed_dates = get_all_filed_dates(facts, since)

        # Incremental skip: filed dates already stored from a prior EDGAR run are
        # idempotent no-ops (upsert_fundamentals_pit is INSERT OR REPLACE on
        # (symbol, as_of=report_date)), so skipping them is a pure cost win that
        # can NEVER change which rows land. Restatements produce a new filed date
        # and a widened --since produces older dates -- both fall outside `stored`
        # and are still processed. Scoped to source="edgar" so the daily
        # yahoo_computed writer's rows never mask an EDGAR filed date.
        # ``--recompute`` turns the skip off: when the computation itself
        # changes (e.g. the 2026-11-30 multi-class share-count fix in
        # ``edgar_fundamentals.extract_shares``), the stored rows are stale and
        # must be rewritten in place (same primary key, so no duplicates).
        stored = store.get_pit_report_dates(symbol, source="edgar", since=since)
        if recompute:
            priced = set()
            pending = [d for d in filed_dates if d not in stored or traded.covers(d)]
            kept = len(filed_dates) - len(pending)
            if kept:
                logger.warning(
                    "%s: %d stored row(s) left alone, no as-traded price for their dates "
                    "(prices cover %s to %s). Recompute again in bulk hours.",
                    symbol, kept, traded.start, traded.through)
        else:
            # A row stored without a market value is redone once its price is
            # known (filed after the last covered session, or a refused job).
            priced = store.get_pit_report_dates(symbol, source="edgar", since=since, priced_only=True)
            pending = [
                d for d in filed_dates
                if d not in stored
                or (d not in priced and traded is not None and pd.notna(traded.price_on(d)))
            ]

        # The filer's share count at every filed date, also before ``since``: each
        # is checked against the ones before it.
        all_dates = get_all_filed_dates(facts, "")
        counts = [edgar_fundamentals.extract_shares(facts, d) for d in all_dates] if pending else []

        for report_date in pending:
            price = traded.price_on(report_date) if traded is not None else float("nan")

            at = all_dates.index(report_date)
            shares = counts[at]
            if shares > 0 and not edgar_fundamentals.share_count_plausible(shares, counts[:at]):
                logger.warning("%s %s: share count %.6g does not fit its earlier filings; market value, "
                               "P/B and yield left blank.", symbol, report_date, shares)
                shares = float("nan")

            ratios = edgar_fundamentals.compute_pit_ratios(facts, report_date, price, shares)
            store.upsert_fundamentals_pit(
                symbol,
                ratios,
                # The computed ratios themselves (NOT the massive raw XBRL
                # payload -- that stays unpersisted by design) so fields with
                # no dedicated typed DB column (e.g. current_ratio) are still
                # retrievable via HistoricalStore.get_fundamentals_raw's
                # raw_json blob instead of being silently dropped.
                ratios,
                report_date=report_date,
                source="edgar",
            )

        # Every filed date still without a price, not only this run's: a row stored
        # blank last time must keep the marker off until its price is known.
        unpriced = [d for d in filed_dates if d not in priced and (traded is None or not traded.covers(d))]
        if unpriced:
            logger.info("%s: %d report date(s) await an as-traded price; the next run retries them.",
                        symbol, len(unpriced))
        if marker is not None and not unpriced:
            # A narrower later run must not shrink what the state says was covered.
            covered_since = since
            if prior_state is not None and prior_state["filing_marker"] == marker:
                covered_since = min(prior_state["since"], since)
            edgar_disk_cache.write_backfill_state(symbol, covered_since, marker)

        n_written = len(pending)
        n_skipped = len(filed_dates) - n_written
        logger.info(
            "Finished %s: %d new, %d already stored", symbol, n_written, n_skipped,
        )
        return (symbol, n_written, n_skipped, None)
    except Exception as exc:
        logger.error("Backfill failed for %s: %s", symbol, exc, exc_info=True)
        return (symbol, 0, 0, str(exc))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--tickers",
        required=True,
        help="Comma separated list of tickers, or 'all' for the operator's "
             "tracked universe (held ∪ watchlists ∪ DEFAULT_TICKERS).",
    )
    parser.add_argument("--since", default="2015-01-01", help="YYYY-MM-DD cutoff")
    parser.add_argument(
        "--recompute",
        action="store_true",
        help="Recompute and overwrite report dates already stored from an earlier "
             "EDGAR run (default: skip them). Use after a fix to the EDGAR "
             "computation itself, e.g. the multi-class share-count fix.",
    )
    args = parser.parse_args()
    # Filed dates are compared as ISO strings, so "2015-1-1" must become "2015-01-01".
    args.since = datetime.strptime(args.since, "%Y-%m-%d").date().isoformat()

    # Shared resolver (data/portfolio_sync.resolve_universe) so the CLI and the
    # trigger_edgar_backfill MCP tool can never drift on what "all" means.
    # allow_live_broker_fetch=False: a headless backfill script must
    # never attempt a live Robinhood TOTP/MFA login (absent RH_MFA_SECRET
    # this falls back to a blocking interactive prompt on a real TTY, or
    # raises immediately headless) just to resolve the universe -- the
    # best available cached snapshot is fine here. See
    # data.portfolio_sync.resolve_universe's own docstring.
    tickers = resolve_universe(args.tickers, allow_live_broker_fetch=False)
    if not tickers:
        logger.error(
            "No tickers to process: --tickers=%r resolved to an empty universe. "
            "Pass explicit tickers, or configure DEFAULT_TICKERS / a Robinhood "
            "snapshot / watchlist files (SYNC_WATCHLIST_FILES).",
            args.tickers,
        )
        return
    logger.info("Resolved %d tickers from --tickers=%r", len(tickers), args.tickers)

    store = HistoricalStore()

    # Pre-warm the CIK cache serially on the main thread (one HTTP request for
    # company_tickers.json; the rest are dict hits) so the worker pool is a pure
    # companyfacts fetcher and unresolvable tickers are logged deterministically
    # up front instead of interleaved across worker logs.
    unresolved = [t for t in tickers if not edgar_fundamentals.get_cik(t)]
    if unresolved:
        logger.warning(
            "Could not resolve CIK for %d ticker(s): %s",
            len(unresolved), ", ".join(sorted(unresolved)),
        )

    # ThreadPoolExecutor over the same shape as data_engine.py's per-symbol
    # fetch. EDGAR_MAX_CONCURRENCY defaults to 4 (a MEMORY knob, not a compliance
    # knob -- the throttle in edgar_fundamentals._throttle guarantees SEC's limit
    # for any worker count; large filers' parsed companyfacts are 50-150 MB each).
    # pool.map preserves input order, so `results` is deterministic regardless of
    # completion order. The DB write stays inside the worker: HistoricalStore is
    # thread-safe (self._lock), and hoisting the write would force all N parsed
    # facts dicts to be held live at once.
    prices = load_traded_closes(tickers, args.since)
    workers = max(1, int(getattr(settings, "EDGAR_MAX_CONCURRENCY", 4)))
    if workers == 1 or len(tickers) <= 1:
        results = [_process_one(s, store, args.since, args.recompute, prices) for s in tickers]
    else:
        worker = partial(_process_one, store=store, since=args.since, recompute=args.recompute,
                         prices=prices)
        with ThreadPoolExecutor(max_workers=min(workers, len(tickers))) as pool:
            results = list(pool.map(worker, tickers))

    _log_summary(results)


def _log_summary(results) -> None:
    """One closing line, with tickers SEC has no data for counted apart from
    real failures (``NO_SEC_DATA_REASONS``), and both groups named."""
    total_written = sum(r[1] for r in results)
    total_skipped = sum(r[2] for r in results)
    no_sec = sorted(r[0] for r in results if r[3] in NO_SEC_DATA_REASONS)
    errored = sorted(
        r[0] for r in results if r[3] is not None and r[3] not in NO_SEC_DATA_REASONS
    )
    logger.info(
        "Backfill complete: %d tickers, %d new rows, %d already stored, "
        "%d without SEC company data%s, %d errored%s.",
        len(results), total_written, total_skipped,
        len(no_sec), f" ({', '.join(no_sec)})" if no_sec else "",
        len(errored), f" ({', '.join(errored)})" if errored else "",
    )

if __name__ == "__main__":
    main()
