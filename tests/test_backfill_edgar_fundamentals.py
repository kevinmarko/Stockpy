"""Tests for scripts/backfill_edgar_fundamentals.py.

Covers two real bugs found in an independent audit of the concurrent-track
SEC EDGAR data-layer commits:

1. ``past_bars.iloc[-1]["close"]`` (lowercase) raised ``KeyError`` against
   ``HistoricalStore.get_bars()``'s real, capitalized OHLCV schema
   (``["Open", "High", "Low", "Close", "Volume"]``) for essentially any real
   ticker with cached bars.
2. The per-ticker loop in ``main()`` had no try/except at all, so that single
   bug (or any other per-ticker failure) aborted the entire backfill batch on
   the first affected ticker, losing every subsequent ticker.

Plus the EDGAR-automation fixes:

3. Direct-path invocation (``python scripts/backfill_edgar_fundamentals.py``, the
   form deploy/crontab.txt and the trigger_edgar_backfill MCP tool both use) died
   with ``ModuleNotFoundError: No module named 'data'`` because the script lacked
   a repo-root sys.path shim. Every prior test imported the module as a package,
   so this survived — ``TestInvocationForms`` exercises the real subprocess form.
4. The incremental skip (``TestIncrementalSkip`` / ``TestSkipRowIdentity``) — a
   SET-based, source-scoped skip that can never change which rows land.
5. Deterministic + dead-letter-safe under the new worker pool
   (``TestConcurrency``).
"""

import subprocess
import sys
from pathlib import Path
from unittest import mock

import pandas as pd
import pytest

from scripts import backfill_edgar_fundamentals as backfill

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _facts_with_one_filing(price_date="2020-01-15"):
    return {
        "facts": {
            "us-gaap": {
                # A 10-K's fiscal-year EPS (compute_pit_ratios reads flow facts
                # as TTM, so the point carries its real annual start/end) and
                # the year-end equity instant.
                "EarningsPerShareBasic": {"units": {"USD/shares": [
                    {"val": 5.0, "start": "2019-01-01", "end": "2019-12-31", "filed": price_date}]}},
                "StockholdersEquity": {"units": {"USD": [
                    {"val": 100000.0, "end": "2019-12-31", "filed": price_date}]}},
            }
        }
    }


def _bars_df():
    return pd.DataFrame(
        {"Open": [9.0], "High": [11.0], "Low": [8.5], "Close": [10.0], "Volume": [1000]},
        index=pd.to_datetime(["2020-01-10"]),
    )


def _facts_with_filings(filed_dates):
    """A companyfacts payload carrying one EPS point per date in *filed_dates*."""
    return {
        "facts": {
            "us-gaap": {
                "EarningsPerShareBasic": {
                    "units": {"USD/shares": [{"val": 5.0, "filed": d} for d in filed_dates]}
                },
                "StockholdersEquity": {
                    "units": {"USD": [{"val": 100000.0, "filed": d} for d in filed_dates]}
                },
            }
        }
    }


class TestFiledDateNamespaceFiltering:
    """Regression for the JPM PIT-coverage anomaly: JPM showed 135 PIT
    fundamentals rows vs. ~47-54 for every comparable ticker, traced to
    ``get_all_filed_dates`` scanning EVERY XBRL namespace in the companyfacts
    payload instead of only the ``dei``/``us-gaap`` namespaces
    ``edgar_fundamentals.extract_shares``/``compute_pit_ratios`` actually
    read. JPM's real companyfacts payload carries a filer-specific ``ffd``
    namespace (Rule 456/457 fee tagging) populated by its near-daily
    Rule 424(b)(2) structured-note pricing supplements -- each one added a
    spurious "report date" with zero fundamentals content. AXP and SYF
    (also bank holding companies, but without that structured-note
    issuance cadence) show no such inflation, confirming this is a
    JPM-specific data shape, not a bank-holding-company-wide one.
    """

    def test_non_fundamentals_namespace_excluded(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "EarningsPerShareBasic": {
                        "units": {"USD/shares": [{"val": 5.0, "filed": "2020-01-15"}]}
                    },
                },
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {"shares": [{"val": 1000.0, "filed": "2020-01-15"}]}
                    },
                },
                # A filer-specific extension namespace (mirrors JPM's real
                # `ffd` fee-tagging facts from daily 424B2 pricing
                # supplements) -- carries no fundamentals data and must be
                # excluded from the report-date scan.
                "ffd": {
                    "NrrtvMaxAggtOfferingPric": {
                        "units": {
                            "USD": [
                                {"val": 1000000, "filed": d}
                                for d in ("2020-02-01", "2020-02-02", "2020-02-03")
                            ]
                        }
                    },
                },
            }
        }

        dates = backfill.get_all_filed_dates(facts, since="2015-01-01")

        assert dates == ["2020-01-15"]
        assert "2020-02-01" not in dates
        assert "2020-02-02" not in dates
        assert "2020-02-03" not in dates

    def test_dei_and_us_gaap_dates_both_included(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "EarningsPerShareBasic": {
                        "units": {"USD/shares": [{"val": 5.0, "filed": "2020-01-15"}]}
                    },
                },
                "dei": {
                    "EntityCommonStockSharesOutstanding": {
                        "units": {"shares": [{"val": 1000.0, "filed": "2020-02-20"}]}
                    },
                },
            }
        }

        dates = backfill.get_all_filed_dates(facts, since="2015-01-01")

        assert dates == ["2020-01-15", "2020-02-20"]

    def test_high_frequency_extension_namespace_does_not_inflate_row_count(self):
        """Directly mirrors the observed magnitude of the JPM bug: ~90 extra
        daily entries from a noise namespace must not survive the filter,
        leaving only the real quarterly-cadence dates."""
        quarterly_dates = [f"202{y}-{m:02d}-15" for y in range(0, 5) for m in (2, 5, 8, 11)]
        noisy_daily_dates = [f"2024-{m:02d}-{d:02d}" for m in (4, 5, 6, 7) for d in range(1, 29)]

        facts = {
            "facts": {
                "us-gaap": {
                    "EarningsPerShareBasic": {
                        "units": {
                            "USD/shares": [{"val": 5.0, "filed": d} for d in quarterly_dates]
                        }
                    },
                },
                "ffd": {
                    "NrrtvMaxAggtOfferingPric": {
                        "units": {
                            "USD": [{"val": 1.0, "filed": d} for d in noisy_daily_dates]
                        }
                    },
                },
            }
        }

        dates = backfill.get_all_filed_dates(facts, since="2015-01-01")

        assert set(dates) == set(quarterly_dates)
        assert len(dates) == len(quarterly_dates)


class _FakeStore:
    """Records every upsert call; get_bars returns a fixed, real-shaped DataFrame.

    ``stored_dates`` seeds ``get_pit_report_dates`` — the set of report_dates a
    prior EDGAR run already persisted (per-symbol dict or a single flat set
    applied to every symbol). Threads may call ``upsert_fundamentals_pit``
    concurrently; ``list.append`` is atomic under the GIL so ``upserts`` stays
    intact regardless of worker count.
    """

    def __init__(self, bars=None, raise_on_get_bars_for=(), stored_dates=None):
        self._bars = bars if bars is not None else _bars_df()
        self._raise_for = set(raise_on_get_bars_for)
        self._stored = stored_dates or {}
        self.pit_calls = []
        self.upserts = []

    def get_bars(self, symbol, lookback_days=504):
        if symbol in self._raise_for:
            raise RuntimeError(f"simulated get_bars failure for {symbol}")
        return self._bars

    def get_pit_report_dates(self, symbol, *, source="edgar", since=None):
        self.pit_calls.append((symbol, source, since))
        if isinstance(self._stored, set):
            return set(self._stored)
        return set(self._stored.get(symbol, set()))

    def upsert_fundamentals_pit(self, symbol, ratios, raw, *, report_date, source):
        self.upserts.append((symbol, report_date, ratios))


def _run_main(
    monkeypatch, tickers, store, get_cik=None, fetch_companyfacts=None, since=None,
    extra_argv=(), fetch_companyfacts_status=None, cik_map_loaded=True,
):
    monkeypatch.setattr(backfill, "HistoricalStore", lambda: store)
    # Explicit ticker lists never touch the network via resolve_universe, but
    # neutralise it anyway so a stray '' never triggers a Robinhood snapshot.
    monkeypatch.setattr(
        backfill.edgar_fundamentals, "get_cik", get_cik or (lambda sym: f"CIK-{sym}")
    )
    # ``fetch_companyfacts`` stubs keep their old meaning: an empty payload is
    # SEC's 404 ("no companyfacts"). A transient failure is ``({}, False)``,
    # passed as ``fetch_companyfacts_status`` (batch review 27 br001).
    facts_fn = fetch_companyfacts or (lambda cik: _facts_with_one_filing())

    def _status(cik):
        facts = facts_fn(cik)
        return facts, not facts

    monkeypatch.setattr(
        backfill.edgar_fundamentals, "fetch_companyfacts_status",
        fetch_companyfacts_status or _status,
    )
    monkeypatch.setattr(backfill.edgar_fundamentals, "cik_map_loaded", lambda: cik_map_loaded)
    # ``_process_one`` reads the CIK and "was the map loaded" in one call
    # (batch review 28 br011): a stub CIK is a loaded answer, a miss follows
    # ``cik_map_loaded``.
    _cik_fn = get_cik or (lambda sym: f"CIK-{sym}")
    monkeypatch.setattr(
        backfill.edgar_fundamentals, "get_cik_status",
        lambda sym: (lambda c: (c, True if c else cik_map_loaded))(_cik_fn(sym)),
    )
    argv = ["backfill_edgar_fundamentals.py", "--tickers", ",".join(tickers)]
    if since is not None:
        argv += ["--since", since]
    argv += list(extra_argv)
    monkeypatch.setattr(sys, "argv", argv)
    backfill.main()


class TestPriceExtractionUsesRealColumnCasing:
    def test_price_extracted_without_crashing(self, monkeypatch):
        """Regression test for the lowercase 'close' KeyError. A real (capitalized)
        bars DataFrame must not raise, and the extracted price must be correct."""
        store = _FakeStore()
        _run_main(monkeypatch, ["AAPL"], store)

        assert len(store.upserts) == 1
        symbol, report_date, ratios = store.upserts[0]
        assert symbol == "AAPL"
        # price=10.0 (from the Close column), shares unavailable -> eps/pe still computed from price.
        assert ratios["eps"] == 5.0
        assert ratios["pe_ratio"] == pytest.approx(10.0 / 5.0)


class TestDeadLetterPerTicker:
    def test_one_bad_ticker_does_not_abort_the_batch(self, monkeypatch, caplog):
        """A failure processing one ticker (in the middle of the batch) must be
        caught and logged, and every other ticker must still be processed --
        mirrors this codebase's dead-letter convention (AGENTS.md SS2)."""
        store = _FakeStore(raise_on_get_bars_for={"BAD"})
        _run_main(monkeypatch, ["AAPL", "BAD", "MSFT"], store)

        processed_symbols = {u[0] for u in store.upserts}
        assert processed_symbols == {"AAPL", "MSFT"}
        assert "BAD" not in processed_symbols
        assert any("BAD" in rec.message for rec in caplog.records)

    def test_missing_cik_still_allows_subsequent_tickers(self, monkeypatch):
        store = _FakeStore()

        def get_cik(sym):
            return None if sym == "UNKNOWN" else f"CIK-{sym}"

        _run_main(monkeypatch, ["UNKNOWN", "AAPL"], store, get_cik=get_cik)

        processed_symbols = {u[0] for u in store.upserts}
        assert processed_symbols == {"AAPL"}

    def test_empty_facts_still_allows_subsequent_tickers(self, monkeypatch):
        store = _FakeStore()

        def fetch_companyfacts(cik):
            return {} if cik == "CIK-NOFACTS" else _facts_with_one_filing()

        _run_main(
            monkeypatch,
            ["NOFACTS", "AAPL"],
            store,
            fetch_companyfacts=fetch_companyfacts,
        )

        processed_symbols = {u[0] for u in store.upserts}
        assert processed_symbols == {"AAPL"}


class TestInvocationForms:
    """The blocker that survived every existing test: only these subprocess forms
    exercise the script the way cron and the MCP tool actually invoke it."""

    def test_direct_path_help_exits_zero(self):
        """`python scripts/backfill_edgar_fundamentals.py --help` — the form cron
        and trigger_edgar_backfill use. Exited 1 with ModuleNotFoundError before
        the repo-root sys.path shim."""
        r = subprocess.run(
            [sys.executable, "scripts/backfill_edgar_fundamentals.py", "--help"],
            cwd=str(_REPO_ROOT), capture_output=True, text=True,
        )
        assert r.returncode == 0, f"stderr:\n{r.stderr}"

    def test_module_form_help_exits_zero(self):
        """`python -m scripts.backfill_edgar_fundamentals --help` — the form the
        weekly-edgar launchd plist uses."""
        r = subprocess.run(
            [sys.executable, "-m", "scripts.backfill_edgar_fundamentals", "--help"],
            cwd=str(_REPO_ROOT), capture_output=True, text=True,
        )
        assert r.returncode == 0, f"stderr:\n{r.stderr}"


class TestIncrementalSkip:
    def test_already_stored_dates_are_skipped(self, monkeypatch):
        """A date already in the EDGAR store is not re-upserted; a new one is.
        Uses a NON-CONTIGUOUS stored set so a regression to a MAX(report_date)
        skip (which would drop the interior new date) is caught."""
        filed = ["2020-01-15", "2021-01-15", "2022-01-15", "2023-01-15"]
        # Stored: first and third. Set-skip => pending is exactly the other two.
        # A MAX-based skip (max stored = 2022) would wrongly drop 2020 and 2021.
        store = _FakeStore(stored_dates={"AAPL": {"2020-01-15", "2022-01-15"}})
        _run_main(
            monkeypatch, ["AAPL"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        written = {u[1] for u in store.upserts}
        assert written == {"2021-01-15", "2023-01-15"}

    def test_all_stored_writes_nothing(self, monkeypatch):
        """A ticker whose every filed date is already stored upserts zero rows
        (the fully-skipped steady-state weekly run) — and does not crash."""
        filed = ["2020-01-15", "2021-01-15"]
        store = _FakeStore(stored_dates={"AAPL": set(filed)})
        _run_main(
            monkeypatch, ["AAPL"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        assert store.upserts == []

    def test_skip_scoped_to_edgar_source(self, monkeypatch):
        """The backfill asks get_pit_report_dates for source='edgar' — so a
        daily yahoo_computed row at the same filed date never masks it."""
        store = _FakeStore()
        _run_main(monkeypatch, ["AAPL"], store)
        assert store.pit_calls, "get_pit_report_dates was never called"
        assert all(source == "edgar" for _, source, _ in store.pit_calls)

    def test_skip_degrades_to_process_everything(self, monkeypatch):
        """When get_pit_report_dates returns set() (its error-degrade), every
        filed date is processed — a broken skip costs time, never rows."""
        filed = ["2020-01-15", "2021-01-15", "2022-01-15"]
        store = _FakeStore(stored_dates=set())  # empty => nothing skipped
        _run_main(
            monkeypatch, ["AAPL"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        assert {u[1] for u in store.upserts} == set(filed)


class TestSkipRowIdentity:
    def test_skip_cannot_change_which_rows_land(self, monkeypatch):
        """Load-bearing: the union of already-stored + newly-written rows is
        IDENTICAL whether or not the skip fired. This is the 'can never change
        which rows land' contract."""
        filed = ["2019-06-01", "2020-06-01", "2021-06-01", "2022-06-01"]

        # (a) Fresh store, nothing skipped: writes every date.
        fresh = _FakeStore(stored_dates=set())
        _run_main(
            monkeypatch, ["AAPL"], fresh,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        fresh_keys = {(u[0], u[1]) for u in fresh.upserts}

        # (b) Store pre-seeded as if a prior run stored two of them (skip fires).
        prior = {"2019-06-01", "2021-06-01"}
        seeded = _FakeStore(stored_dates={"AAPL": prior})
        _run_main(
            monkeypatch, ["AAPL"], seeded,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        seeded_union = {("AAPL", d) for d in prior} | {
            (u[0], u[1]) for u in seeded.upserts
        }

        assert seeded_union == fresh_keys


class TestConcurrency:
    @pytest.mark.parametrize("workers", [1, 4])
    def test_upsert_keyset_is_deterministic_across_worker_counts(
        self, monkeypatch, workers
    ):
        """The set of (symbol, report_date) rows written is identical at
        EDGAR_MAX_CONCURRENCY 1 vs 4 (order may differ; the key-set may not)."""
        monkeypatch.setattr(backfill.settings, "EDGAR_MAX_CONCURRENCY", workers)
        filed = ["2020-01-15", "2021-01-15"]
        store = _FakeStore()
        _run_main(
            monkeypatch, ["AAPL", "MSFT", "GOOG"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        keys = {(u[0], u[1]) for u in store.upserts}
        assert keys == {
            (s, d) for s in ("AAPL", "MSFT", "GOOG") for d in filed
        }

    def test_dead_letter_under_concurrency(self, monkeypatch):
        """One bad ticker still doesn't abort the batch when the pool is active
        (an exception escaping into pool.map would kill every sibling)."""
        monkeypatch.setattr(backfill.settings, "EDGAR_MAX_CONCURRENCY", 4)
        store = _FakeStore(raise_on_get_bars_for={"BAD"})
        _run_main(monkeypatch, ["AAPL", "BAD", "MSFT"], store)
        assert {u[0] for u in store.upserts} == {"AAPL", "MSFT"}


class TestUniverseResolution:
    def test_empty_universe_aborts_without_processing(self, monkeypatch, caplog):
        """--tickers resolving to an empty universe logs an error and processes
        nothing (never a silent crash)."""
        store = _FakeStore()
        monkeypatch.setattr(backfill, "HistoricalStore", lambda: store)
        monkeypatch.setattr(backfill, "resolve_universe", lambda spec, **kwargs: [])
        monkeypatch.setattr(sys, "argv", ["backfill_edgar_fundamentals.py", "--tickers", "all"])
        backfill.main()
        assert store.upserts == []
        assert any("empty universe" in rec.message.lower() for rec in caplog.records)


class TestRecompute:
    def test_recompute_rewrites_already_stored_dates(self, monkeypatch):
        """Audit w318 remediation: after the multi-class share-count fix the
        stored EDGAR rows are stale, so ``--recompute`` must re-upsert every
        filed date instead of skipping the ones already stored."""
        filed = ["2020-01-15", "2021-01-15"]
        store = _FakeStore(stored_dates={"AAPL": set(filed)})
        _run_main(
            monkeypatch, ["AAPL"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
            extra_argv=["--recompute"],
        )
        assert {u[1] for u in store.upserts} == set(filed)

    def test_without_recompute_stored_dates_are_still_skipped(self, monkeypatch):
        filed = ["2020-01-15", "2021-01-15"]
        store = _FakeStore(stored_dates={"AAPL": set(filed)})
        _run_main(
            monkeypatch, ["AAPL"], store,
            fetch_companyfacts=lambda cik: _facts_with_filings(filed),
        )
        assert store.upserts == []


class TestRunSummarySeparatesNoSecDataFromErrors:
    """Overnight 2026-12-08 logged "5 errored" for a clean run: four tickers with
    no CIK (ETFs, an ADR) and one 20-F filer with no facts. Those are "SEC has
    nothing", not failures, and the summary must say so and name each group."""

    def _summary(self, caplog):
        lines = [r.getMessage() for r in caplog.records if "Backfill complete" in r.getMessage()]
        assert len(lines) == 1
        return lines[0]

    def test_no_cik_and_no_facts_are_not_counted_as_errors(self, monkeypatch, caplog):
        caplog.set_level("INFO")
        store = _FakeStore(raise_on_get_bars_for={"BAD"})

        def get_cik(sym):
            return None if sym == "ETF1" else f"CIK-{sym}"

        def fetch_companyfacts(cik):
            return {} if cik == "CIK-ADR1" else _facts_with_one_filing()

        _run_main(
            monkeypatch, ["AAPL", "ETF1", "ADR1", "BAD"], store,
            get_cik=get_cik, fetch_companyfacts=fetch_companyfacts,
        )
        line = self._summary(caplog)
        assert "2 without SEC company data (ADR1, ETF1)" in line
        assert "1 errored (BAD)" in line

    def test_a_failed_companyfacts_fetch_is_an_error_not_missing_sec_data(self, monkeypatch, caplog):
        """Batch review 27 br001: a timeout or 5xx returns an empty payload too.
        Only SEC's 404 means "no companyfacts"; anything else is an error."""
        caplog.set_level("INFO")

        def status(cik):
            if cik == "CIK-ADR1":
                return {}, True            # SEC answered 404
            if cik == "CIK-DOWN":
                return {}, False           # timeout / 5xx / breaker open
            return _facts_with_one_filing(), False

        _run_main(monkeypatch, ["AAPL", "ADR1", "DOWN"], _FakeStore(),
                  fetch_companyfacts_status=status)
        line = self._summary(caplog)
        assert "1 without SEC company data (ADR1)" in line
        assert "1 errored (DOWN)" in line

    def test_an_unloadable_ticker_map_is_an_error_for_every_ticker(self, monkeypatch, caplog):
        """Batch review 27 br001: SEC's ticker map could not be downloaded (no
        stale copy on disk), so ``get_cik`` misses for every ticker. That is a
        failed run, not 2 tickers SEC has no data for."""
        caplog.set_level("INFO")
        _run_main(monkeypatch, ["AAPL", "MSFT"], _FakeStore(),
                  get_cik=lambda sym: None, cik_map_loaded=False)
        line = self._summary(caplog)
        assert "0 without SEC company data," in line
        assert "2 errored (AAPL, MSFT)" in line

    def test_clean_run_reports_zero_of_each(self, monkeypatch, caplog):
        caplog.set_level("INFO")
        _run_main(monkeypatch, ["AAPL"], _FakeStore())
        line = self._summary(caplog)
        assert "0 without SEC company data," in line
        assert line.endswith("0 errored.")
