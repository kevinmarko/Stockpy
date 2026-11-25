"""
tests/test_portfolio_sync.py
============================
Offline tests for Task 1.4 — Portfolio & Watchlist Synchronization Engine
(``data/portfolio_sync.py``, including the plain-text watchlist helpers that
moved here from the removed ``data/robinhood_client.py``).

All Robinhood and market-data calls are monkey-patched.  The tests cover:

* **happy path**         — held + watchlist + file inputs produce one deduped,
                             fully-classified ``SyncReport``;
* **coverage gaps**      — a held symbol with no quote/bar is classified
                             ``EQUITY_ONLY`` (NOT silently dropped) and its
                             P&L derivation uses Robinhood's cost basis;
* **dedup + sort**       — overlapping sources collapse into one alphabetised
                             universe;
* **async dry-run**      — ``async_sync_now(persist_default_tickers=False)``
                             skips the ``.env`` write side-effect;
* **env_io guard**       — a permission failure inside the persist step is
                             swallowed and never propagates (CONSTRAINT #6).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

# ---------------------------------------------------------------------------
# Test doubles — minimal stand-ins for AccountSnapshot,
# CompositeProvider, and the shared.env_io.write_setting side-effect.
# ---------------------------------------------------------------------------


@dataclass
class _FakePosition:
    """Mimics ``data.robinhood_portfolio.PortfolioPosition`` for tests."""

    symbol: str
    quantity: float
    average_cost: float
    current_price: float
    market_value: float
    unrealized_pl: float = 0.0


@dataclass
class _FakeSnapshot:
    """Mimics ``data.robinhood_portfolio.AccountSnapshot``."""

    positions: dict[str, _FakePosition]
    buying_power: float = 1_000.0
    total_equity: float = 10_000.0
    total_dividends: float = 0.0
    fetched_at: datetime = datetime.now(timezone.utc)


@dataclass
class _FakeQuote:
    symbol: str
    price: float
    is_stale: bool
    source: str = "fmp"


class _FakeProvider:
    """Mimics ``data.market_data.CompositeProvider`` for the sync probe."""

    quote_source = "fmp"

    def __init__(
        self,
        *,
        covered: set | None = None,
        has_funds: set | None = None,
        stale: set | None = None,
    ):
        self._covered = covered or set()
        self._has_funds = has_funds or set()
        self._stale = stale or set()

    def get_latest_quote(self, symbol: str) -> _FakeQuote:
        if symbol not in self._covered:
            raise RuntimeError(f"no quote for {symbol}")
        return _FakeQuote(
            symbol=symbol, price=100.0 + len(symbol), is_stale=symbol in self._stale,
        )

    def get_intraday_bars(self, symbol: str, lookback_days: int = 5):
        if symbol not in self._covered:
            raise RuntimeError(f"no bars for {symbol}")
        idx = pd.date_range("2025-01-01", periods=lookback_days)
        return pd.DataFrame(
            {
                "Open": 100.0, "High": 101.0, "Low": 99.0,
                "Close": 100.5, "Volume": 1_000,
            },
            index=idx,
        )

    def get_fundamentals(self, symbol: str) -> dict[str, Any]:
        if symbol in self._has_funds:
            return {"trailingPE": 12.0, "marketCap": 5e9}
        return {}


# ---------------------------------------------------------------------------
# Module-under-test imports happen INSIDE each test so the monkeypatching
# fixtures see fresh module state.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_market_provider(monkeypatch):
    """Each test gets its own provider — avoid singleton bleed across tests."""

    import data.market_data as md

    monkeypatch.setattr(md, "_default_provider", None, raising=False)
    yield


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_build_sync_report_happy_path(monkeypatch, tmp_path):
    """Held + watchlist-file inputs produce one deduped, classified report."""
    from data import portfolio_sync as ps
    from settings import settings

    # This test's expected universe is a closed, hand-enumerated set (holdings
    # + the one watchlist file below) -- it must NOT also pick up whatever
    # real file(s) an operator's own .env happens to point SYNC_WATCHLIST_FILES
    # at (e.g. a real, populated `watchlist.txt` sitting at the repo root when
    # pytest is invoked from there). Neither a bool nor a `shared.env_io.
    # SECRET_KEYS` member, so conftest.py's blanket per-test reset does not
    # cover it -- pin it explicitly, matching this file's other
    # SYNC_WATCHLIST_FILES-aware tests below.
    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    held = {
        "AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0),
        "MSFT": _FakePosition("MSFT", 5, 300.0, 320.0, 1_600.0),
    }
    snap = _FakeSnapshot(positions=held)

    mega_tech = tmp_path / "mega_tech.txt"
    mega_tech.write_text("NVDA\nGOOG\nAAPL\n", encoding="utf-8")  # AAPL overlaps holdings

    # Force build_sync_report to use our fake provider.
    provider = _FakeProvider(
        covered={"AAPL", "MSFT", "NVDA", "GOOG"},
        has_funds={"AAPL", "MSFT", "NVDA"},
    )
    monkeypatch.setattr(ps, "get_provider", lambda: provider, raising=False)
    import data.market_data as md

    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap, watchlist_files=[mega_tech])

    # Universe = holdings ∪ watchlist, deduped.
    assert sorted(report.symbols.keys()) == ["AAPL", "GOOG", "MSFT", "NVDA"]

    # AAPL: held + full coverage + on a watchlist.
    aapl = report.symbols["AAPL"]
    assert aapl.held is True
    assert aapl.coverage is ps.CoverageStatus.FULL
    assert aapl.watchlists == ("file:mega_tech.txt",)
    # Delta uses live quote (100 + len("AAPL")=4 → 104) − avg cost 150 = -46
    assert aapl.cost_basis_delta_per_share == pytest.approx(104.0 - 150.0)

    # GOOG: not held, quoted but no fundamentals → QUOTES_ONLY.
    goog = report.symbols["GOOG"]
    assert goog.held is False
    assert goog.coverage is ps.CoverageStatus.QUOTES_ONLY

    # n_full counts only full-coverage rows.
    assert report.n_full == 3  # AAPL, MSFT, NVDA
    assert report.n_equity_only == 0
    assert report.n_uncovered == 0


# ---------------------------------------------------------------------------
# Stale quote coverage — otherwise-FULL symbol with a stale quote → STALE
# ---------------------------------------------------------------------------


def test_stale_quote_produces_stale_status_not_full(monkeypatch):
    """A symbol with quote + bars + fundamentals all reachable, but whose
    quote is flagged ``is_stale=True`` (delayed feed / past the provider's
    staleness threshold), must be classified STALE -- distinct from FULL --
    rather than being silently folded into FULL."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0)}
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(
        covered={"AAPL"}, has_funds={"AAPL"}, stale={"AAPL"},
    )
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap)

    aapl = report.symbols["AAPL"]
    assert aapl.is_stale_quote is True
    assert aapl.coverage is ps.CoverageStatus.STALE
    assert aapl.coverage is not ps.CoverageStatus.FULL
    assert report.n_stale == 1
    assert report.n_full == 0


def test_fresh_quote_still_classifies_full(monkeypatch):
    """Sanity check: a fresh quote with full coverage still produces FULL,
    not STALE -- the new status must be additive, not a regression on the
    existing happy path."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0)}
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered={"AAPL"}, has_funds={"AAPL"}, stale=set())
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap)

    aapl = report.symbols["AAPL"]
    assert aapl.is_stale_quote is False
    assert aapl.coverage is ps.CoverageStatus.FULL
    assert report.n_stale == 0
    assert report.n_full == 1


# ---------------------------------------------------------------------------
# Forecast coverage — forecast_symbols → SymbolStatus.forecast_available
#
# Regression coverage for the api/data_api.py::get_sync_report() wiring that
# threads ForecastTracker.get_covered_symbols() into build_sync_report()'s
# forecast_symbols kwarg. build_sync_report() itself already supported this
# parameter (added in the original Task 1.4 implementation), but it had ZERO
# test coverage of its own -- every existing test either omits the kwarg
# entirely or the caller-side tests in tests/test_data_api.py only assert the
# mock was invoked with **kwargs, never that a real membership check happens.
# ---------------------------------------------------------------------------


def test_forecast_symbols_marks_covered_symbol_available(monkeypatch):
    """A symbol present in forecast_symbols must report forecast_available=True."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {
        "AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0),
        "MSFT": _FakePosition("MSFT", 5, 300.0, 320.0, 1_600.0),
    }
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered={"AAPL", "MSFT"}, has_funds={"AAPL", "MSFT"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap, forecast_symbols=["AAPL"])

    assert report.symbols["AAPL"].forecast_available is True
    # MSFT is held and fully covered by market data, but has NO forecast --
    # must NOT be marked available just because it's otherwise fully covered.
    assert report.symbols["MSFT"].forecast_available is False


def test_forecast_symbols_lookup_is_case_insensitive(monkeypatch):
    """forecast_symbols may come back lowercase/mixed-case from an upstream
    source -- build_sync_report must uppercase both sides before comparing."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0)}
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap, forecast_symbols=["aapl"])

    assert report.symbols["AAPL"].forecast_available is True


def test_no_forecast_symbols_arg_defaults_every_symbol_to_unavailable(monkeypatch):
    """Backward compatibility: every pre-existing caller of build_sync_report()
    (investyo_mcp_server.py, gui/panels/live_inventory.py, this module's own
    async_sync_now default-arg call, and most existing tests in this file)
    never passes forecast_symbols at all. That call shape must keep working
    unchanged -- forecast_symbols defaults to None, and every symbol degrades
    to forecast_available=False (never raises, never fabricates True)."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0)}
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    # No forecast_symbols kwarg at all -- must not raise (TypeError or
    # otherwise) and must not fabricate forecast_available=True.
    report = ps.build_sync_report(snap)

    assert report.symbols["AAPL"].forecast_available is False


def test_empty_forecast_symbols_list_marks_all_unavailable(monkeypatch):
    """An explicit empty list (e.g. ForecastTracker.get_covered_symbols()
    degrading to [] on a DB error) must behave identically to omitting the
    kwarg -- every symbol forecast_available=False, never raises."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"AAPL": _FakePosition("AAPL", 10, 150.0, 175.0, 1_750.0)}
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap, forecast_symbols=[])

    assert report.symbols["AAPL"].forecast_available is False


# ---------------------------------------------------------------------------
# Coverage gaps — held but uncovered  →  EQUITY_ONLY (never dropped)
# ---------------------------------------------------------------------------


def test_held_uncovered_classified_equity_only(monkeypatch):
    """A held symbol with no market-data coverage must surface as EQUITY_ONLY."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {
        "OBSCURE": _FakePosition("OBSCURE", 100, 5.0, 0.0, 0.0),
    }
    snap = _FakeSnapshot(positions=held)


    provider = _FakeProvider(covered=set(), has_funds=set())
    monkeypatch.setattr(md, "get_provider", lambda: provider)

    report = ps.build_sync_report(snap)

    sym = report.symbols["OBSCURE"]
    assert sym.held is True
    # Upgraded from UNCOVERED → EQUITY_ONLY because it's held.
    assert sym.coverage is ps.CoverageStatus.EQUITY_ONLY
    # No fabricated price.
    assert sym.current_price != sym.current_price  # NaN check
    assert sym.cost_basis_delta_per_share != sym.cost_basis_delta_per_share  # NaN
    # Equity view falls back to qty * avg_cost for total-equity rollup.
    assert report.held_total_equity() == pytest.approx(100 * 5.0)
    assert sym.diagnostic, "diagnostic must record which leg failed"


def test_held_unpriced_robinhood_position_with_none_market_value(monkeypatch):
    """An unpriced Robinhood holding now carries market_value None (not 0.0);
    the sync report must treat it as unknown, not crash on float(None)."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"UNPX": _FakePosition("UNPX", 100, 5.0, None, None, None)}
    snap = _FakeSnapshot(positions=held)
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(covered=set()))

    report = ps.build_sync_report(snap)

    sym = report.symbols["UNPX"]
    assert sym.held is True
    assert sym.market_value != sym.market_value  # NaN: unknown, never 0.0
    assert report.held_total_equity() == pytest.approx(100 * 5.0)


def test_held_position_with_null_stored_qty_has_unknown_market_value(monkeypatch, tmp_path):
    """A stored position whose qty is NULL comes back from HistoricalStore as
    0 shares (PortfolioPosition's documented "not held" sentinel; the live
    fetch does the same for a holding with no quantity). The sync report then
    marked it held with market_value = 0 * price = 0.0 -- a fabricated
    valuation (CONSTRAINT #4). The share count is unknown, so quantity and
    market_value are NaN and the position adds nothing to held equity."""
    import sqlite3 as _sqlite3

    import data.market_data as md
    from data import portfolio_sync as ps
    from data.historical_store import HistoricalStore
    from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition

    db = tmp_path / "hs.db"
    store = HistoricalStore(db_path=str(db))
    pos = PortfolioPosition(
        symbol="NOQTY", quantity=3.0, average_cost=50.0, current_price=60.0,
        market_value=180.0, unrealized_pl=30.0, unrealized_pl_pct=20.0,
        dividends_received=0.0, name="N",
    )
    snap_id = store.save_account_snapshot(AccountSnapshot(
        fetched_at=datetime.now(timezone.utc), buying_power=1.0, total_equity=2.0,
        total_dividends=0.0, positions={"NOQTY": pos},
    ))
    with _sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE account_positions SET qty = NULL, market_value = NULL "
            "WHERE snapshot_id = ?", (snap_id,),
        )
    loaded = store.latest_account_snapshot()
    assert loaded.positions["NOQTY"].quantity == 0.0  # the store's sentinel

    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(covered={"NOQTY"}))
    report = ps.build_sync_report(loaded)

    sym = report.symbols["NOQTY"]
    assert sym.held is True
    assert sym.current_price == sym.current_price  # a real live quote
    assert sym.market_value != sym.market_value, "unknown qty -> NaN, never 0.0"
    assert sym.quantity != sym.quantity
    assert report.held_total_equity() == pytest.approx(0.0)
    assert report.held_total_equity() == report.held_total_equity()  # never NaN


def test_held_position_with_unknown_qty_keeps_robinhood_reported_value(monkeypatch):
    """With no share count but a real Robinhood-reported market value (its
    ``equity`` field), that real value is kept rather than discarded."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {"RHMV": _FakePosition("RHMV", 0.0, 50.0, 60.0, 180.0)}
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(covered={"RHMV"}))
    report = ps.build_sync_report(_FakeSnapshot(positions=held))
    assert report.symbols["RHMV"].market_value == pytest.approx(180.0)
    assert report.held_total_equity() == pytest.approx(180.0)


def test_held_position_with_unknown_average_cost_does_not_crash(monkeypatch):
    """``PortfolioPosition.average_cost`` is None when Robinhood (or the stored
    row) gave no average cost. The per-symbol loop used to do
    ``float(getattr(pos, "average_cost", nan))``, i.e. ``float(None)`` ->
    TypeError, which broke the whole sync report. It must read as NaN (this
    module's "no average cost"), and an unpriced holding with no cost then
    contributes nothing to held equity rather than a made-up number."""
    import data.market_data as md
    from data import portfolio_sync as ps

    held = {
        "NOCOST": _FakePosition("NOCOST", 10, None, None, None, None),
        "OK": _FakePosition("OK", 2, 50.0, 60.0, 120.0, 20.0),
    }
    snap = _FakeSnapshot(positions=held)
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(covered=set()))

    report = ps.build_sync_report(snap)

    nocost = report.symbols["NOCOST"]
    assert nocost.held is True
    assert nocost.avg_cost != nocost.avg_cost  # NaN: unknown, never 0.0
    assert report.symbols["OK"].avg_cost == pytest.approx(50.0)
    assert report.held_total_equity() == pytest.approx(120.0)


# ---------------------------------------------------------------------------
# Dedup + sort
# ---------------------------------------------------------------------------


def test_universe_dedup_and_sort(monkeypatch, tmp_path):
    """Overlapping sources collapse to one alphabetised universe."""
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    # See test_build_sync_report_happy_path's identical comment above --
    # a real operator .env's SYNC_WATCHLIST_FILES must not leak extra
    # tickers into this test's hand-enumerated expected universe.
    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}
    snap = _FakeSnapshot(positions=held)

    list_a = tmp_path / "list_a.txt"
    list_a.write_text("MSFT\nAAPL\n", encoding="utf-8")
    list_b = tmp_path / "list_b.txt"
    list_b.write_text("aapl\nNVDA\n", encoding="utf-8")
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(
        covered={"AAPL", "MSFT", "NVDA"}, has_funds=set()
    ))

    report = ps.build_sync_report(snap, watchlist_files=[list_a, list_b])
    assert sorted(report.symbols.keys()) == ["AAPL", "MSFT", "NVDA"]
    # AAPL appears in both watchlists.
    assert set(report.symbols["AAPL"].watchlists) == {"file:list_a.txt", "file:list_b.txt"}


def test_probe_crash_for_one_symbol_does_not_abort_the_others(monkeypatch, tmp_path):
    """Probes run in a thread pool; one that raises is dead-lettered as
    UNKNOWN for that symbol only, and the rest still classify."""
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}
    wl = tmp_path / "l.txt"
    wl.write_text("MSFT\nNVDA\n", encoding="utf-8")
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(
        covered={"AAPL", "MSFT", "NVDA"}, has_funds={"AAPL", "MSFT", "NVDA"}
    ))
    real_probe = ps._probe_symbol_coverage

    def _probe(sym, provider, **kw):
        if sym == "MSFT":
            raise RuntimeError("boom")
        return real_probe(sym, provider, **kw)

    monkeypatch.setattr(ps, "_probe_symbol_coverage", _probe)
    report = ps.build_sync_report(_FakeSnapshot(positions=held), watchlist_files=[wl])
    assert list(report.symbols) == ["AAPL", "MSFT", "NVDA"]
    assert report.symbols["MSFT"].coverage is ps.CoverageStatus.UNKNOWN
    assert report.symbols["AAPL"].coverage is ps.CoverageStatus.FULL
    assert report.symbols["NVDA"].coverage is ps.CoverageStatus.FULL


# ---------------------------------------------------------------------------
# fundamentals_from_store — read endpoints never fetch fundamentals live
# ---------------------------------------------------------------------------


class _CountingProvider(_FakeProvider):
    """A provider that records every live fundamentals call."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.fundamentals_calls: list[str] = []

    def get_fundamentals(self, symbol: str) -> dict[str, Any]:
        self.fundamentals_calls.append(symbol)
        return super().get_fundamentals(symbol)


def _store_with_rows(tmp_path, rows: dict[str, tuple[dict, dict]]):
    from data.historical_store import HistoricalStore

    db = tmp_path / "hist.db"
    store = HistoricalStore(str(db))
    for sym, (typed, raw) in rows.items():
        store._upsert_fundamentals(sym, typed, raw, "test")
    return str(db)


def _point_store_at(monkeypatch, db_path: str):
    import data.historical_store as hs

    real_cls = hs.HistoricalStore

    def _factory(db_path_arg=None, *, readonly=False):
        return real_cls(db_path, readonly=readonly)

    monkeypatch.setattr(hs, "HistoricalStore", _factory)


def _typed(**over):
    base = {k: float("nan") for k in (
        "pe_ratio", "pb_ratio", "roe", "dividend_yield", "market_cap",
        "eps", "operating_margin", "debt_to_equity",
    )}
    base.update(over)
    return base


def test_store_mode_reads_db_and_never_calls_provider_fundamentals(monkeypatch, tmp_path):
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
    db = _store_with_rows(tmp_path, {
        "AAPL": (_typed(pe_ratio=30.0), {"trailingPE": 30.0}),
        "EMPT": (_typed(), {}),
    })
    _point_store_at(monkeypatch, db)
    provider = _CountingProvider(
        covered={"AAPL", "MSFT", "EMPT"}, has_funds={"AAPL", "MSFT", "EMPT"}
    )
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {s: _FakePosition(s, 1, 100.0, 100.0, 100.0) for s in ("AAPL", "MSFT", "EMPT")}

    report = ps.build_sync_report(
        _FakeSnapshot(positions=held), fundamentals_from_store=True
    )

    assert provider.fundamentals_calls == []
    assert report.symbols["AAPL"].coverage is ps.CoverageStatus.FULL
    assert report.symbols["AAPL"].has_fundamentals is True
    # No stored row: honestly not covered, never assumed.
    assert report.symbols["MSFT"].coverage is ps.CoverageStatus.QUOTES_ONLY
    assert "fundamentals:not_in_store" in report.symbols["MSFT"].diagnostic
    # A stored row with no real values does not count as covered.
    assert report.symbols["EMPT"].has_fundamentals is False
    assert "fundamentals:empty" in report.symbols["EMPT"].diagnostic
    assert report.fundamentals_source == "fundamentals_history (stored)"


def test_store_mode_unreadable_store_degrades_without_live_fetch(monkeypatch):
    import data.historical_store as hs
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    def _boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(hs, "HistoricalStore", _boom)
    provider = _CountingProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}

    report = ps.build_sync_report(
        _FakeSnapshot(positions=held), fundamentals_from_store=True
    )

    assert provider.fundamentals_calls == []
    assert report.symbols["AAPL"].has_fundamentals is False
    assert "fundamentals:store_unavailable" in report.symbols["AAPL"].diagnostic


def test_default_mode_still_probes_fundamentals_live(monkeypatch):
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
    provider = _CountingProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}

    report = ps.build_sync_report(_FakeSnapshot(positions=held))

    assert provider.fundamentals_calls == ["AAPL"]
    assert report.symbols["AAPL"].coverage is ps.CoverageStatus.FULL


# ---------------------------------------------------------------------------
# Async sync — dry-run skips the .env write
# ---------------------------------------------------------------------------


def test_async_sync_now_dry_run_skips_env_write(monkeypatch, tmp_path):
    """``persist_default_tickers=False`` must NOT touch shared.env_io."""
    import data.market_data as md
    from data import portfolio_sync as ps
    import shared.env_io as env_io
    from settings import settings

    # See test_build_sync_report_happy_path's comment above -- pin so a real
    # operator .env's SYNC_WATCHLIST_FILES can't inflate n_total past the
    # single held AAPL position this test expects.
    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    snap = _FakeSnapshot(positions={
        "AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0),
    })

    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(
        covered={"AAPL"}, has_funds={"AAPL"}
    ))
    # Redirect the cache path so the test doesn't pollute repo state.
    monkeypatch.setattr(ps, "_CACHE_PATH", tmp_path / "sync_report.json")

    write_calls: list = []

    def _spy_write(key, value):
        write_calls.append((key, value))
        return ""

    monkeypatch.setattr(env_io, "write_setting", _spy_write)

    report = asyncio.run(ps.async_sync_now(
        snap, persist_default_tickers=False,
    ))

    assert report.n_total == 1
    # No env write at all — even DEFAULT_TICKERS must be skipped.
    assert write_calls == []
    # Cache WAS written (refreshes the GUI panel without env IO).
    assert (tmp_path / "sync_report.json").exists()


def test_async_sync_now_persist_swallows_env_io_failure(monkeypatch, tmp_path):
    """A failing env_io.write_setting must NOT propagate (CONSTRAINT #6)."""
    import data.market_data as md
    from data import portfolio_sync as ps
    import shared.env_io as env_io
    from settings import settings

    # See test_build_sync_report_happy_path's comment above.
    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    snap = _FakeSnapshot(positions={
        "AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0),
    })
    monkeypatch.setattr(md, "get_provider", lambda: _FakeProvider(
        covered={"AAPL"}, has_funds={"AAPL"}
    ))
    monkeypatch.setattr(ps, "_CACHE_PATH", tmp_path / "sync_report.json")

    def _boom(key, value):
        raise env_io.SecretWriteError(f"refused {key}")

    monkeypatch.setattr(env_io, "write_setting", _boom)

    # Must not raise — the GUI refresh handler must complete.
    report = asyncio.run(ps.async_sync_now(snap))
    assert report.n_total == 1
    # Cache still persisted.
    assert (tmp_path / "sync_report.json").exists()


def _persist_with_env_spy(monkeypatch, tmp_path, symbols):
    """Run _persist_sync_report for a report over *symbols* with the .env
    write spied (never the real .env); return the spied writes."""
    from data import portfolio_sync as ps
    import shared.env_io as env_io

    monkeypatch.setattr(ps, "_CACHE_PATH", tmp_path / "sync_report.json")
    writes: list = []
    monkeypatch.setattr(env_io, "write_setting", lambda k, v: writes.append((k, v)) or "")
    report = ps.SyncReport(
        generated_at=datetime.now(timezone.utc),
        positions=(),
        watchlists={},
        symbols={s: _status(ps, s) for s in symbols},
        provider_source="test",
        fundamentals_source="test",
    )
    ps._persist_sync_report(report, persist_default_tickers=True)
    return writes


def _status(ps, sym):
    nan = float("nan")
    return ps.SymbolStatus(
        symbol=sym, coverage=ps.CoverageStatus.UNKNOWN, held=False, quantity=0.0,
        avg_cost=nan, current_price=nan, cost_basis_delta_per_share=nan,
        market_value=nan, is_stale_quote=False, quote_source="",
        has_fundamentals=False, forecast_available=False, watchlists=(),
        diagnostic="",
    )


def test_persist_default_tickers_updates_a_stored_runtime_flags_override(monkeypatch, tmp_path):
    """CLAUDE.md: a .env write of a key must also update or clear that key's
    runtime-flags store override, or the stored value silently wins
    (precedence: shell env > store > .env). DEFAULT_TICKERS is neither a
    secret nor a bootstrap key, so the writer accepts it into the store; a
    sync that rewrote only .env left the old stored list in force."""
    import runtime_flags
    import runtime_flags_writer
    from settings import settings

    monkeypatch.setattr(settings, "DEFAULT_TICKERS", ["OLD"])
    seeded = runtime_flags_writer.write_override("DEFAULT_TICKERS", ["OLD", "STALE"], actor="test")
    assert seeded.ok, seeded.reason

    writes = _persist_with_env_spy(monkeypatch, tmp_path, ["AAPL", "MSFT"])

    assert writes == [("DEFAULT_TICKERS", ["AAPL", "MSFT"])]
    flags, error = runtime_flags.load_store()
    assert error is None
    assert flags.get("DEFAULT_TICKERS") == ["AAPL", "MSFT"]
    assert list(settings.DEFAULT_TICKERS) == ["AAPL", "MSFT"]


def test_persist_default_tickers_creates_no_store_entry_when_none_existed(monkeypatch, tmp_path):
    """No stored override -> the .env write alone is effective; nothing is
    added to the runtime-flags store."""
    import runtime_flags

    writes = _persist_with_env_spy(monkeypatch, tmp_path, ["AAPL"])

    assert writes == [("DEFAULT_TICKERS", ["AAPL"])]
    flags, _error = runtime_flags.load_store()
    assert "DEFAULT_TICKERS" not in flags


# ---------------------------------------------------------------------------
# Plain-text watchlist helpers (moved from data/robinhood_client.py, 2026-11)
# ---------------------------------------------------------------------------


def test_sanitize_and_file_tickers(tmp_path):
    """File-backed watchlists honour the '# comment' + dedupe convention."""
    from data import portfolio_sync as ps

    wl = tmp_path / "wl.txt"
    wl.write_text(
        "AAPL\n"
        "msft\n"
        "# this is a comment\n"
        "\n"
        "AAPL\n"  # duplicate
        "  goog  \n"
    )
    assert ps._file_tickers(wl) == ["AAPL", "GOOG", "MSFT"]


class TestSanitizeTickers:
    def test_uppercases_strips_dedupes_sorts(self):
        from data.portfolio_sync import _sanitize_tickers
        assert _sanitize_tickers([" aapl ", "MSFT", "aapl"]) == ["AAPL", "MSFT"]

    def test_non_string_entries_dropped(self):
        from data.portfolio_sync import _sanitize_tickers
        assert _sanitize_tickers(["AAPL", 123, None, {"x": 1}]) == ["AAPL"]

    def test_comment_prefixed_entries_dropped(self):
        from data.portfolio_sync import _sanitize_tickers
        assert _sanitize_tickers(["AAPL", "# a comment", ""]) == ["AAPL"]


class TestFileTickers:
    def test_missing_file_returns_empty(self, tmp_path):
        from data.portfolio_sync import _file_tickers
        assert _file_tickers(tmp_path / "does_not_exist.txt") == []

    def test_read_exception_degrades_to_empty(self, monkeypatch, tmp_path):
        from data.portfolio_sync import _file_tickers
        f = tmp_path / "watchlist.txt"
        f.write_text("aapl\n", encoding="utf-8")

        def _raise(*a, **k):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "read_text", _raise)
        assert _file_tickers(f) == []


class TestWatchlistFilesFromEnv:
    """Reads settings.SYNC_WATCHLIST_FILES via the `settings` singleton, not
    os.environ -- pydantic-settings loads .env into Settings only."""

    def test_unset_returns_empty(self, monkeypatch):
        from data.portfolio_sync import _watchlist_files_from_env
        from settings import settings
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        assert _watchlist_files_from_env() == []

    def test_parses_colon_separated_paths(self, monkeypatch):
        from data.portfolio_sync import _watchlist_files_from_env
        from settings import settings
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", "/a/b.txt: /c/d.txt :")
        assert [str(p) for p in _watchlist_files_from_env()] == ["/a/b.txt", "/c/d.txt"]


class TestRobinhoodClientRemoved:
    """``data/robinhood_client.py`` is gone (2026-11): its login only worked
    inside the isolated login worker and nothing in production passed a
    client, so Robinhood "Lists" never reached the universe."""

    def test_module_is_gone(self):
        import importlib.util
        assert importlib.util.find_spec("data.robinhood_client") is None

    def test_build_sync_report_takes_no_client(self):
        import inspect

        from data import portfolio_sync as ps
        assert "client" not in inspect.signature(ps.build_sync_report).parameters
        assert "client" not in inspect.signature(ps.async_sync_now).parameters


# ---------------------------------------------------------------------------
# resolve_universe — the "all" sentinel shared by the EDGAR backfill CLI/MCP
# ---------------------------------------------------------------------------


class TestResolveUniverse:
    def test_explicit_list_never_touches_robinhood_or_market(self, monkeypatch):
        """An explicit comma list is sanitized (upper/strip/dedupe/sort) with NO
        snapshot fetch, NO market probe, NO DB — the hot/common path stays free."""
        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps

        def _boom(*a, **k):  # pragma: no cover - must never run
            raise AssertionError("explicit list must not fetch an account snapshot")

        monkeypatch.setattr(rp, "fetch_account_snapshot", _boom)
        assert ps.resolve_universe("msft, aapl ,AAPL,goog") == ["AAPL", "GOOG", "MSFT"]

    def test_all_degrades_to_default_tickers_when_no_snapshot(self, monkeypatch):
        """The cron/headless degrade path: a failed snapshot fetch still yields
        DEFAULT_TICKERS (CONSTRAINT #6) — never a crash, never empty by accident."""
        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(
            rp, "fetch_account_snapshot",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no creds")),
        )
        # No file-backed watchlists in play. Read via the `settings`
        # singleton, not os.environ (fixed 2026-08).
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        got = ps.resolve_universe("all")
        assert got == sorted({t.upper() for t in settings.DEFAULT_TICKERS})

    def test_all_unions_holdings_watchlist_files_and_defaults(self, monkeypatch, tmp_path):
        """'all' = held ∪ watchlist files ∪ DEFAULT_TICKERS, via a probe_market=False
        build_sync_report (zero per-symbol market I/O)."""
        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps
        from settings import settings

        # A held position and a file-backed watchlist entry.
        held = {"NVDA": _FakePosition("NVDA", 3, 100.0, 300.0, 300.0)}
        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: _FakeSnapshot(positions=held))
        wl = tmp_path / "wl.txt"
        wl.write_text("TSLA\n# a comment\nNVDA\n", encoding="utf-8")
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", str(wl))

        got = ps.resolve_universe("all")
        expected = sorted(
            {"NVDA", "TSLA"} | {t.upper() for t in settings.DEFAULT_TICKERS}
        )
        assert got == expected

    def test_all_passes_probe_market_false(self, monkeypatch):
        """resolve_universe must never trigger a per-symbol market probe (pure
        waste in a universe-resolve). Spy on build_sync_report's kwargs."""
        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps

        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: None)
        seen = {}

        def _spy(snapshot, **kwargs):
            seen.update(kwargs)

            @dataclass
            class _R:
                symbols: dict[str, Any]

            return _R(symbols={})

        monkeypatch.setattr(ps, "build_sync_report", _spy)
        ps.resolve_universe("all")
        assert seen.get("probe_market") is False

    def test_all_never_calls_interactive_login(self, monkeypatch):
        """The 'all' path must use the cached account snapshot, never a
        robin_stocks login (which can block on a device-approval prompt)."""
        import robin_stocks.robinhood as r

        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps
        from settings import settings

        def _no_login(*a, **k):  # pragma: no cover - must never run
            raise AssertionError("resolve_universe must not call robin_stocks login")

        monkeypatch.setattr(r, "login", _no_login)
        monkeypatch.setattr(
            rp, "fetch_account_snapshot",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no creds")),
        )
        # Read via the `settings` singleton, not os.environ (fixed 2026-08).
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        # Completes (returns DEFAULT_TICKERS) without ever hitting login().
        assert ps.resolve_universe("all")


# ---------------------------------------------------------------------------
# resolve_universe — symbol-rating auto-drop (settings.SYMBOL_RATING_AUTO_DROP_ENABLED)
# ---------------------------------------------------------------------------


class _FakeRatingStore:
    """Minimal stand-in for rating.symbol_rating_store.SymbolRatingStore --
    only the surface resolve_universe() actually calls."""

    last_kwargs: dict[str, Any] | None = None

    def __init__(self, *, excluded=None, boom=False, readonly=False):
        self._excluded = excluded or set()
        self._boom = boom
        self.readonly = readonly

    def get_excluded_symbols(self, *, threshold_cycles, known_symbols=None):
        type(self).last_kwargs = {
            "threshold_cycles": threshold_cycles,
            "known_symbols": set(known_symbols) if known_symbols is not None else None,
        }
        if self._boom:
            raise RuntimeError("DB unavailable")
        return set(self._excluded)


class TestResolveUniverseSymbolRatingAutoDrop:
    def test_flag_off_never_touches_rating_store(self, monkeypatch):
        """Default (SYMBOL_RATING_AUTO_DROP_ENABLED=False) must be byte-identical
        to pre-change behavior -- the rating store is never even imported/called."""
        import data.robinhood_portfolio as rp
        from data import portfolio_sync as ps
        from settings import settings

        held = {"NVDA": _FakePosition("NVDA", 3, 100.0, 300.0, 300.0)}
        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: _FakeSnapshot(positions=held))
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)

        def _boom(*a, **k):  # pragma: no cover - must never run
            raise AssertionError("rating store must not be constructed when the flag is off")

        import rating.symbol_rating_store as rating_store_mod
        monkeypatch.setattr(rating_store_mod, "SymbolRatingStore", _boom)

        got = ps.resolve_universe("all")
        expected = sorted({"NVDA"} | {t.upper() for t in settings.DEFAULT_TICKERS})
        assert got == expected

    def test_auto_drop_excludes_non_held_symbol(self, monkeypatch):
        import data.robinhood_portfolio as rp
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        held = {"NVDA": _FakePosition("NVDA", 3, 100.0, 300.0, 300.0)}
        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: _FakeSnapshot(positions=held))
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        monkeypatch.setattr(settings, "DEFAULT_TICKERS", ["NVDA", "BADSTOCK"])

        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            lambda **kw: _FakeRatingStore(excluded={"BADSTOCK"}, **kw),
        )

        got = ps.resolve_universe("all")
        assert "BADSTOCK" not in got
        assert "NVDA" in got

    def test_auto_drop_never_excludes_a_held_symbol(self, monkeypatch):
        """Non-negotiable safety invariant: even if the store (incorrectly, or
        due to a stale most-recent row) reports a held symbol as excluded,
        resolve_universe's own defensive subtraction must keep it."""
        import data.robinhood_portfolio as rp
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        held = {"NVDA": _FakePosition("NVDA", 3, 100.0, 300.0, 300.0)}
        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: _FakeSnapshot(positions=held))
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        monkeypatch.setattr(settings, "DEFAULT_TICKERS", [])

        # Store (incorrectly) reports the held symbol as excluded.
        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            lambda **kw: _FakeRatingStore(excluded={"NVDA"}, **kw),
        )

        got = ps.resolve_universe("all")
        assert "NVDA" in got

    def test_auto_drop_store_failure_fails_open(self, monkeypatch):
        """A DB hiccup in get_excluded_symbols must leave the universe
        completely unaffected (CONSTRAINT #6) -- never shrink it."""
        import data.robinhood_portfolio as rp
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        held = {"NVDA": _FakePosition("NVDA", 3, 100.0, 300.0, 300.0)}
        monkeypatch.setattr(rp, "fetch_account_snapshot", lambda *a, **k: _FakeSnapshot(positions=held))
        monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        monkeypatch.setattr(settings, "DEFAULT_TICKERS", ["NVDA", "BADSTOCK"])

        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            lambda **kw: _FakeRatingStore(boom=True, **kw),
        )

        got = ps.resolve_universe("all")
        expected = sorted({"NVDA", "BADSTOCK"})
        assert got == expected


# ---------------------------------------------------------------------------
# compute_tracked_universe() / load_env_watchlist() -- the shared primitives
# behind the daemon universe-divergence fix (see
# docs/known_issues/daemon_universe_watchlist_divergence.md). main.py's
# _build_universe()/_load_watchlist() and pipeline/production_steps.py's
# AsyncDataFetchStep both delegate to these now instead of drifting.
# ---------------------------------------------------------------------------


class TestComputeTrackedUniverse:
    def test_union_of_held_watchlist_discovered(self, monkeypatch):
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
        got = ps.compute_tracked_universe(
            held=["aapl"], watchlist=["msft"], discovered=["nvda"], default_tickers=["ibm"],
        )
        assert got == ["AAPL", "MSFT", "NVDA"]

    def test_default_tickers_used_only_when_union_empty(self, monkeypatch):
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
        assert ps.compute_tracked_universe(default_tickers=["SPY"]) == ["SPY"]
        # Any non-empty input at all suppresses the fallback.
        got = ps.compute_tracked_universe(watchlist=["QQQ"], default_tickers=["SPY"])
        assert got == ["QQQ"]

    def test_everything_empty_returns_empty_list(self, monkeypatch):
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
        assert ps.compute_tracked_universe() == []

    def test_rating_exclusion_never_drops_held(self, monkeypatch):
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            lambda **kw: _FakeRatingStore(excluded={"NVDA", "MSFT"}, **kw),
        )

        got = ps.compute_tracked_universe(held=["NVDA"], watchlist=["MSFT"], discovered=["TSLA"])
        # NVDA is held -> never dropped even though the rating store excludes
        # it; MSFT is watchlist-only and correctly dropped; TSLA survives.
        assert got == ["NVDA", "TSLA"]

    def test_rating_exclusion_lookup_failure_fails_open(self, monkeypatch):
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)
        monkeypatch.setattr(settings, "SYMBOL_RATING_DROP_THRESHOLD_CYCLES", 5)
        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            lambda **kw: _FakeRatingStore(boom=True, **kw),
        )

        got = ps.compute_tracked_universe(watchlist=["NVDA", "MSFT"])
        assert got == ["MSFT", "NVDA"]

    def test_apply_rating_exclusion_false_skips_the_store_entirely(self, monkeypatch):
        import rating.symbol_rating_store as rating_store_mod
        from data import portfolio_sync as ps
        from settings import settings

        monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", True)

        def _boom(**kw):
            raise AssertionError("SymbolRatingStore must not be constructed when apply_rating_exclusion=False")

        monkeypatch.setattr(rating_store_mod, "SymbolRatingStore", _boom)
        got = ps.compute_tracked_universe(watchlist=["NVDA"], apply_rating_exclusion=False)
        assert got == ["NVDA"]


class TestLoadEnvWatchlist:
    def test_value_that_is_only_an_inline_comment_is_blank_without_warning(
        self, monkeypatch, tmp_path, caplog
    ):
        """python-dotenv keeps ``WATCHLIST=   # note`` as the literal comment."""
        import logging

        from data import portfolio_sync as ps

        monkeypatch.setattr(
            ps.settings, "WATCHLIST", "# Plain text comma-separated fallback ticker list"
        )
        with caplog.at_level(logging.WARNING, logger="data.portfolio_sync"):
            got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_inline_comment_suffix_is_stripped_before_the_comma_split(
        self, monkeypatch, tmp_path, caplog
    ):
        import logging

        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "aapl # core, msft  # second")
        with caplog.at_level(logging.WARNING, logger="data.portfolio_sync"):
            got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == ["AAPL", "MSFT"]
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_comment_value_still_merges_with_file_tickers(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "# nothing here")
        wl = tmp_path / "watchlist.txt"
        wl.write_text("nvda\n")
        assert ps.load_env_watchlist(str(wl)) == ["NVDA"]

    def test_a_genuinely_bad_token_is_still_rejected_with_a_warning(
        self, monkeypatch, tmp_path, caplog
    ):
        import logging

        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "AAPL,THIS_IS_FAR_TOO_LONG_TO_BE_A_TICKER")
        with caplog.at_level(logging.WARNING, logger="data.portfolio_sync"):
            got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == ["AAPL"]
        assert any("rejected" in r.getMessage() for r in caplog.records)

    def test_env_var_only(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "aapl, msft")
        got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == ["AAPL", "MSFT"]

    def test_file_only(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "")
        wl = tmp_path / "watchlist.txt"
        wl.write_text("nvda\n# a comment\ntsla\n\n")
        got = ps.load_env_watchlist(str(wl))
        assert got == ["NVDA", "TSLA"]

    def test_env_and_file_merge_deduped(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "AAPL")
        wl = tmp_path / "watchlist.txt"
        wl.write_text("AAPL\nMSFT\n")
        got = ps.load_env_watchlist(str(wl))
        assert got == ["AAPL", "MSFT"]

    def test_neither_configured_returns_empty(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "")
        got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == []

    def test_env_var_inline_comment_artifact_is_rejected_not_fetched(self, monkeypatch, tmp_path, caplog):
        """Regression test for the 2026-08 pipeline hang: python-dotenv does not
        strip a trailing '# comment' from an unquoted, otherwise-blank value, so
        WATCHLIST=                    # Plain text comma-separated fallback ticker list
        sets the real env var to the literal comment text. That text must never
        be treated as a ticker and handed to a live bars fetch."""
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "# Plain text comma-separated fallback ticker list")
        with caplog.at_level("WARNING"):
            got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == []  # never fetched; since 2026-11 also not a WARNING (see below)
        assert "rejected" not in caplog.text

    def test_env_var_mixed_valid_and_garbage_keeps_only_valid(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "aapl, # a stray comment fragment, msft")
        got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == ["AAPL", "MSFT"]

    def test_file_ticker_with_embedded_whitespace_is_rejected(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "")
        wl = tmp_path / "watchlist.txt"
        # A line that survives the '#'-prefix comment filter (doesn't start
        # with '#') but is obviously not a real ticker.
        wl.write_text("nvda\nnot a real ticker\ntsla\n")
        got = ps.load_env_watchlist(str(wl))
        assert got == ["NVDA", "TSLA"]

    def test_implausibly_long_candidate_is_rejected(self, monkeypatch, tmp_path):
        from data import portfolio_sync as ps

        monkeypatch.setattr(ps.settings, "WATCHLIST", "AAPL," + "X" * 40)
        got = ps.load_env_watchlist(str(tmp_path / "does_not_exist.txt"))
        assert got == ["AAPL"]


# ---------------------------------------------------------------------------
# prices_from_store: quotes/bars from the last stored daily close
# ---------------------------------------------------------------------------


class _QuoteCountingProvider(_FakeProvider):
    """Records every live quote and bars call."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.quote_calls: list[str] = []
        self.bars_calls: list[str] = []

    def get_latest_quote(self, symbol: str):
        self.quote_calls.append(symbol)
        return super().get_latest_quote(symbol)

    def get_intraday_bars(self, symbol: str, lookback_days: int = 5):
        self.bars_calls.append(symbol)
        return super().get_intraday_bars(symbol, lookback_days)


def _store_with_bars(tmp_path, bars: dict[str, tuple[str, float]], funds=()):
    from data.historical_store import HistoricalStore

    db = tmp_path / "hist.db"
    store = HistoricalStore(str(db))
    conn = store._get_conn()
    for sym, (date, close) in bars.items():
        conn.execute(
            "INSERT OR REPLACE INTO price_bars (symbol, date, open, high, low, "
            "close, adj_close, volume, source, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'test', '2026-01-01')",
            (sym, date, close, close, close, close, close, 1000),
        )
    conn.commit()
    for sym in funds:
        store._upsert_fundamentals(sym, _typed(pe_ratio=20.0), {"trailingPE": 20.0}, "test")
    return str(db)


def test_stored_price_lookup_flags_outdated_bars(monkeypatch, tmp_path):
    from data import portfolio_sync as ps

    db = _store_with_bars(tmp_path, {
        "FRESH": ("2026-10-02", 50.0),   # Friday before a Saturday "today"
        "OLD": ("2026-09-20", 40.0),
        "ZERO": ("2026-10-02", 0.0),
    })
    _point_store_at(monkeypatch, db)
    lookup = ps._stored_price_lookup(today=pd.Timestamp("2026-10-03"))

    assert lookup("FRESH") == (50.0, False)
    assert lookup("old") == (40.0, True)       # case-insensitive, outdated
    assert lookup("ZERO") is None               # never a $0 price
    assert lookup("MISSING") is None


def test_stored_price_lookup_tolerates_holiday_gap(monkeypatch, tmp_path):
    from data import portfolio_sync as ps

    # Friday after Thanksgiving (Thu 2026-11-26): the newest bar is
    # Wednesday's, 2 business days back, and must still count as current.
    db = _store_with_bars(tmp_path, {"X": ("2026-11-25", 10.0)})
    _point_store_at(monkeypatch, db)
    lookup = ps._stored_price_lookup(today=pd.Timestamp("2026-11-27"))
    assert lookup("X") == (10.0, False)


def test_prices_from_store_skips_live_quotes_and_falls_back_for_gaps(monkeypatch, tmp_path):
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
    today = pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize()
    fresh = (today - pd.tseries.offsets.BDay(1)).strftime("%Y-%m-%d")
    db = _store_with_bars(
        tmp_path,
        {"AAPL": (fresh, 150.0), "STAL": ("2020-01-02", 9.0)},
        funds=("AAPL", "STAL", "MSFT"),
    )
    _point_store_at(monkeypatch, db)
    provider = _QuoteCountingProvider(
        covered={"AAPL", "STAL", "MSFT"}, has_funds={"AAPL", "STAL", "MSFT"}
    )
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {s: _FakePosition(s, 1, 100.0, 100.0, 100.0) for s in ("AAPL", "STAL", "MSFT")}

    report = ps.build_sync_report(
        _FakeSnapshot(positions=held),
        fundamentals_from_store=True,
        prices_from_store=True,
    )

    # Only MSFT (no stored bar) hits the network.
    assert provider.quote_calls == ["MSFT"]
    assert provider.bars_calls == ["MSFT"]

    aapl = report.symbols["AAPL"]
    assert aapl.coverage is ps.CoverageStatus.FULL
    assert aapl.current_price == 150.0
    assert aapl.is_stale_quote is True
    assert aapl.quote_source == "price_bars (stored close)"

    # An outdated stored bar is still priced, but coverage says STALE.
    assert report.symbols["STAL"].coverage is ps.CoverageStatus.STALE
    assert report.symbols["STAL"].current_price == 9.0

    msft = report.symbols["MSFT"]
    assert msft.coverage is ps.CoverageStatus.FULL
    assert msft.quote_source == "fmp"


def test_prices_from_store_unreadable_store_uses_live_probe(monkeypatch):
    import data.historical_store as hs
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)

    def _boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(hs, "HistoricalStore", _boom)
    provider = _QuoteCountingProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}

    report = ps.build_sync_report(_FakeSnapshot(positions=held), prices_from_store=True)

    assert provider.quote_calls == ["AAPL"]
    assert report.symbols["AAPL"].coverage is ps.CoverageStatus.FULL


def test_default_mode_keeps_live_quotes(monkeypatch, tmp_path):
    import data.market_data as md
    from data import portfolio_sync as ps
    from settings import settings

    monkeypatch.setattr(settings, "SYNC_WATCHLIST_FILES", None)
    db = _store_with_bars(tmp_path, {"AAPL": ("2026-10-02", 150.0)})
    _point_store_at(monkeypatch, db)
    provider = _QuoteCountingProvider(covered={"AAPL"}, has_funds={"AAPL"})
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    held = {"AAPL": _FakePosition("AAPL", 1, 100.0, 100.0, 100.0)}

    ps.build_sync_report(_FakeSnapshot(positions=held))
    assert provider.quote_calls == ["AAPL"]


def test_async_sync_now_persists_off_the_event_loop(monkeypatch):
    """Review follow-up (2026-11-24): the cache and .env writes run in a
    worker thread, not on the event loop the API handlers share."""
    import threading

    from data import portfolio_sync as ps

    report = object()
    monkeypatch.setattr(ps, "build_sync_report", lambda *a, **k: report)
    seen = {}

    def _persist(rep, persist):
        seen["thread"] = threading.current_thread()
        seen["args"] = (rep, persist)

    monkeypatch.setattr(ps, "_persist_sync_report", _persist)

    async def _run():
        seen["loop_thread"] = threading.current_thread()
        return await ps.async_sync_now(None, persist_default_tickers=True)

    assert asyncio.run(_run()) is report
    assert seen["args"] == (report, True)
    assert seen["thread"] is not seen["loop_thread"]
