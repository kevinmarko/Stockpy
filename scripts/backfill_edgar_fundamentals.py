"""CLI backfill script that pulls point-in-time historical fundamentals from SEC EDGAR (via data/edgar_fundamentals.py) for a ticker universe and persists them into the HistoricalStore fundamentals history."""

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from pathlib import Path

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

from data import edgar_disk_cache, edgar_fundamentals  # noqa: E402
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

def _process_one(symbol: str, store: HistoricalStore, since: str, recompute: bool = False):
    """Fetch → compute → upsert one symbol's PIT fundamentals.

    Returns a small summary tuple ``(symbol, n_written, n_skipped, error)`` and
    NEVER raises — an exception escaping into ``ThreadPoolExecutor.map`` would
    abort the entire batch at the first bad ticker, re-introducing the very
    dead-letter regression the per-symbol try/except exists to prevent. The
    returned tuple stays tiny on purpose: ``pool.map`` retains all N results, so
    returning the parsed (50–150 MB) facts dict would blow up memory at scale.
    """
    try:
        logger.info("Processing %s...", symbol)
        cik = edgar_fundamentals.get_cik(symbol)
        if not cik:
            if not edgar_fundamentals.cik_map_loaded():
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

        # Get historical bars for price lookup. get_bars()'s lookback_days
        # defaults to 504 (~2 years) -- far short of a multi-year PIT backfill
        # (--since defaults to 2015-01-01). Compute a lookback that actually
        # reaches "since", or every report_date older than ~2 years silently
        # gets no matching bar -> NaN price -> NaN pe_ratio/pb_ratio/market_cap.
        since_dt = datetime.strptime(since, "%Y-%m-%d")
        lookback_days = max((datetime.now() - since_dt).days + 30, 504)
        bars = store.get_bars(symbol, lookback_days=lookback_days)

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
        if recompute:
            pending = list(filed_dates)
        else:
            stored = store.get_pit_report_dates(symbol, source="edgar", since=since)
            pending = [d for d in filed_dates if d not in stored]

        for report_date in pending:
            # Find latest price ON OR BEFORE report_date
            price = float('nan')
            if not bars.empty:
                # pandas slicing. Bar columns are capitalized (Open/High/Low/
                # Close/Volume) -- see HistoricalStore.get_bars's shape contract.
                past_bars = bars[bars.index <= report_date]
                if not past_bars.empty:
                    price = float(past_bars.iloc[-1]["Close"])

            shares = edgar_fundamentals.extract_shares(facts, report_date)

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

        if marker is not None:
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
    workers = max(1, int(getattr(settings, "EDGAR_MAX_CONCURRENCY", 4)))
    if workers == 1 or len(tickers) <= 1:
        results = [_process_one(s, store, args.since, args.recompute) for s in tickers]
    else:
        worker = partial(_process_one, store=store, since=args.since, recompute=args.recompute)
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
