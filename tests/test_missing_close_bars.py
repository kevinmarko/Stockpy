"""
tests/test_missing_close_bars.py -- daily bars with a missing close.

Rule under test (``data/bar_cleaning.py``): a bar with a missing or non-finite
open/high/low/close is dropped when a usable bar follows it, and KEPT when it
is the latest, so yesterday's close never stands in for today's price.

Real code end to end; only the vendor boundary is faked (``yfinance.Ticker``,
``data.fmp_client.historical_eod``, a hand-written bars provider). Temp SQLite
DB per test, store clock pinned, fully offline.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import data.historical_store as hs
import main_orchestrator
from data.bar_cleaning import drop_interior_gaps, last_close_day
from data.historical_store import (
    PARTIAL_BAR_ATTR,
    STALE_BARS_ATTR,
    SUBSTITUTED_BARS_ATTR,
    HistoricalStore,
)
from data.market_data import FMPProvider, YFinanceProvider
from processing_engine import ProcessingEngine, calculate_rolling_beta
from settings import settings
from tests.lookahead_check import engine_indicator_frame, make_synthetic_ohlcv
from tests.test_execute_broker_orders import (
    MockBroker,
    _install_fmp_paper_stack,
    _make_ts_store,
)
from tests.test_historical_store_stale_primary_substitution import (
    FROZEN,
    NOW_DAY,
    _composite,
    _db_rows,
    _FakeVendor,
    _pin,
    _settings,
)

SYM = "ET"  # the symbol _db_rows reads by default
WIDE = 20_000
BACKFILL = 777  # recognisable cold-start request size
D2, D1, D, NEXT = "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"
NAN = float("nan")


def _bars(end: str = D, n: int = 40, *, no_close=()) -> pd.DataFrame:
    """Business-day OHLCV ending at ``end``; dates in ``no_close`` lose Close."""
    idx = pd.bdate_range(end=end, periods=n)
    close = [20.0 + (d - pd.Timestamp("2026-01-01")).days * 0.01 for d in idx]
    df = pd.DataFrame(
        {"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e6},
        index=idx,
    )
    df.loc[df.index.isin(pd.to_datetime(list(no_close))), "Close"] = NAN
    return df


def _ts(*days: str) -> list:
    return [pd.Timestamp(d) for d in days]


class _FakeTicker:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def history(self, **_kwargs) -> pd.DataFrame:
        out = self._frame.copy()
        out.index = out.index.tz_localize("America/New_York")
        return out


def _yahoo(frame: pd.DataFrame):
    return patch("yfinance.Ticker", lambda _symbol: _FakeTicker(frame))


class _Provider:
    """Hand-written primary bars vendor: serves ``frame``, records requests."""

    source_name = "fmp"

    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame
        self.fail = False
        self.calls: list = []

    def get_intraday_bars(self, symbol, lookback_days=252, interval="1d"):
        self.calls.append(int(lookback_days))
        if self.fail:
            raise RuntimeError("vendor down")
        out = self.frame.tail(int(lookback_days)).copy()
        out.attrs["source"] = "fmp"
        return out


@pytest.fixture
def db(tmp_path, monkeypatch) -> str:
    monkeypatch.setattr(settings, "BARS_BACKFILL_DAYS", BACKFILL)
    return str(tmp_path / "bars.db")


def _get(db, monkeypatch, provider, day: str, hour: int, minute: int = 0, **store_kw):
    _pin(monkeypatch, day, hour, minute)
    store = HistoricalStore(db_path=db, **store_kw)
    return store.get_bars(SYM, lookback_days=WIDE, provider=provider)


def _stored_close(db: str, day: str) -> float:
    rows = _db_rows(db).set_index("date")["close"]
    return NAN if pd.isna(rows.loc[day]) else float(rows.loc[day])


# ── The helper ───────────────────────────────────────────────────────────────


class TestDropInteriorGaps:
    def test_interior_gaps_are_dropped_and_the_trailing_run_is_kept(self):
        df = _bars(n=8, no_close=["2026-11-12", D1, D])
        df.attrs["source"] = "yfinance"
        out = drop_interior_gaps(df)
        pd.testing.assert_frame_equal(out, df.drop(pd.Timestamp("2026-11-12")))
        assert out.attrs == {"source": "yfinance"}

    @pytest.mark.parametrize("column,value", [("Open", NAN), ("High", NAN), ("Low", NAN),
                                              ("Close", np.inf), ("High", -np.inf)])
    def test_any_missing_or_infinite_price_field_makes_a_bar_unusable(self, column, value):
        df = _bars(n=5)
        df.loc[pd.Timestamp(D1), column] = value
        assert list(drop_interior_gaps(df).index) == [t for t in df.index if t != pd.Timestamp(D1)]

    def test_object_column_from_the_store_is_coerced(self):
        df = _bars(n=5)
        df["Close"] = df["Close"].astype(object)
        df.loc[pd.Timestamp(D1), "Close"] = None
        assert pd.Timestamp(D1) not in drop_interior_gaps(df).index

    def test_frame_with_no_usable_row_is_returned_as_is(self):
        df = _bars(n=5)
        df["Close"] = pd.Series([None] * 5, index=df.index, dtype=object)
        assert drop_interior_gaps(df) is df

    def test_clean_frame_is_returned_as_is_and_missing_volume_does_not_count(self):
        df = _bars(n=5)
        df.loc[pd.Timestamp(D1), "Volume"] = NAN
        assert drop_interior_gaps(df) is df

    @pytest.mark.parametrize("n,gaps,warns", [
        (60, 3, True), (60, 2, False),
        (120, 0, False),  # three gaps, all older than the last 50 rows
    ])
    def test_warns_only_for_three_unusable_rows_in_the_last_fifty(self, n, gaps, warns, caplog):
        df = _bars(n=n)
        positions = [5, 7, 9] if n == 120 else [n - 4 - 2 * i for i in range(gaps)]
        df.iloc[positions, df.columns.get_loc("Close")] = NAN
        with caplog.at_level(logging.WARNING):
            assert len(drop_interior_gaps(df, label="ZZZ")) == n - len(positions)
        assert any("ZZZ" in r.getMessage() for r in caplog.records) is warns

    def test_last_close_day_names_the_last_finite_close(self):
        df = _bars(n=5, no_close=[D])
        df.index = df.index + pd.Timedelta(hours=16)
        assert last_close_day(df) == pd.Timestamp(D1)
        assert last_close_day(_bars(n=3).assign(Close=NAN)) is None
        assert last_close_day(pd.DataFrame()) is None
        assert last_close_day(None) is None


# ── yfinance provider and the frozen-primary fallback ────────────────────────


class TestYFinanceProvider:
    def test_daily_bars_drop_interior_gaps_before_taking_the_tail(self):
        with _yahoo(_bars(no_close=["2026-11-13", D])):
            out = YFinanceProvider().get_intraday_bars(SYM, lookback_days=10)
        assert len(out) == 10  # ten rows that survived, not ten minus the gap
        assert pd.Timestamp("2026-11-13") not in out.index
        assert out.index[-1] == pd.Timestamp(D) and np.isnan(out["Close"].iloc[-1])

    def test_ranged_bars_drop_interior_gaps_and_keep_the_latest(self):
        with _yahoo(_bars(no_close=[D2, D])):
            out = YFinanceProvider().get_daily_bars_between(
                SYM, pd.Timestamp("2026-11-13").date(), pd.Timestamp(D).date())
        assert list(out.index) == _ts("2026-11-13", "2026-11-16", D1, D)
        assert np.isnan(out["Close"].iloc[-1])

    def test_hourly_bars_are_left_alone(self):
        """Unchanged guard: the rule is for daily bars only."""
        frame = _bars(n=5, no_close=[D1])
        with _yahoo(frame):
            out = YFinanceProvider().get_intraday_bars(SYM, lookback_days=5, interval="1h")
        assert len(out) == 5 and np.isnan(out["Close"].loc[pd.Timestamp(D1)])

    def test_newer_rows_without_a_close_do_not_replace_a_frozen_fmp_frame(self, monkeypatch):
        _pin(monkeypatch, NOW_DAY, 17)
        newer = [d for d in pd.bdate_range(FROZEN, NOW_DAY) if d > pd.Timestamp(FROZEN)]
        with _settings(), \
             patch.object(FMPProvider, "get_intraday_bars", side_effect=_FakeVendor(FROZEN)), \
             _yahoo(_bars(NOW_DAY, no_close=newer)):
            out = _composite().get_intraday_bars(SYM, lookback_days=30)
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert out.index[-1] == pd.Timestamp(FROZEN)


# ── Bar store ────────────────────────────────────────────────────────────────


class TestStoreReads:
    def test_stored_interior_null_is_not_served_but_stays_stored(self, db, monkeypatch):
        out = _get(db, monkeypatch, _Provider(_bars(no_close=[D2])), D, 17, 30)
        assert pd.Timestamp(D2) not in out.index and out["Close"].notna().all()
        assert np.isnan(_stored_close(db, D2))
        ro = HistoricalStore(db_path=db, readonly=True).read_stored_bars(SYM, WIDE)
        pd.testing.assert_index_equal(ro.index, out.index)

    def test_readonly_tail_without_closes_hides_neither_a_good_row_nor_adds_a_gap(
        self, db, monkeypatch
    ):
        """Stored: ..D-2 good, D-1 NULL (latest). Fetched tail: D-2 and D-1
        without a close, D good."""
        _get(db, monkeypatch, _Provider(_bars(D1, no_close=[D1])), D1, 17, 30)
        tail = _Provider(_bars(D, no_close=[D2, D1]))
        out = _get(db, monkeypatch, tail, D, 17, readonly=True)
        assert len(tail.calls) == 1
        assert out.index[-1] == pd.Timestamp(D) and pd.Timestamp(D1) not in out.index
        assert out.loc[pd.Timestamp(D2), "Close"] == pytest.approx(
            _bars().loc[pd.Timestamp(D2), "Close"], abs=1e-9)

    def test_same_vendor_splice_keeps_good_closes_and_drops_the_old_gap(self):
        kept = _bars(D1, no_close=[D1])
        tail = _bars(D, n=4, no_close=[D2, D1])  # D-3 is good in both
        kept.attrs["source"] = tail.attrs["source"] = "yfinance"
        out = hs._splice_same_vendor_tail(kept, tail)
        assert out is not None
        assert list(out.index[-3:]) == _ts("2026-11-16", D2, D)
        assert out["Close"].notna().all()


class TestStoreWrites:
    def test_a_missing_close_never_replaces_a_final_close(self, db, monkeypatch):
        provider = _Provider(_bars(D))
        _get(db, monkeypatch, provider, D, 17, 30)
        before = _stored_close(db, D)
        provider.frame = _bars(NEXT, no_close=[D])
        out = _get(db, monkeypatch, provider, NEXT, 17)
        assert len(provider.calls) == 2
        assert _stored_close(db, D) == before
        assert out.loc[pd.Timestamp(D), "Close"] == before

    def test_an_eleven_oclock_price_does_not_become_the_final_close(self, db, monkeypatch):
        provider = _Provider(_bars(D))
        _get(db, monkeypatch, provider, D, 11)
        assert not np.isnan(_stored_close(db, D))
        provider.frame = _bars(D, no_close=[D])
        out = _get(db, monkeypatch, provider, D, 17)
        assert np.isnan(_stored_close(db, D))
        assert out.index[-1] == pd.Timestamp(D) and np.isnan(out["Close"].iloc[-1])
        again = _get(db, monkeypatch, provider, D, 18)
        assert len(provider.calls) == 3
        assert again.attrs[STALE_BARS_ATTR] == D1

    @pytest.mark.parametrize("readonly", [False, True])
    def test_an_eleven_oclock_price_is_gone_once_a_later_bar_arrives_without_it(
        self, db, monkeypatch, readonly
    ):
        """The real yfinance parser drops D's empty row before the store sees it,
        so D is absent from the next day's frame rather than NULL in it."""
        _get(db, monkeypatch, _Provider(_bars(D1)), D1, 11)
        with _yahoo(_bars(D, no_close=[D1])):
            out = _get(db, monkeypatch, YFinanceProvider(), D, 11, readonly=readonly)
        assert pd.Timestamp(D) in out.index
        assert pd.Timestamp(D1) not in out.index

    def test_a_final_bar_survives_a_later_frame_that_leaves_it_out(self, db, monkeypatch):
        _get(db, monkeypatch, _Provider(_bars(D1)), D1, 17, 30)
        before = _stored_close(db, D1)
        with _yahoo(_bars(D, no_close=[D1])):
            out = _get(db, monkeypatch, YFinanceProvider(), D, 17, 30)
        assert out.loc[pd.Timestamp(D1), "Close"] == before == _stored_close(db, D1)

    def test_a_frame_with_no_high_at_all_does_not_blank_a_final_bar(self, db, monkeypatch):
        _get(db, monkeypatch, _Provider(_bars(D)), D, 17, 30)
        one = _bars(D).tail(1).assign(High=np.nan)
        store = HistoricalStore(db_path=db)
        store._upsert_bars(SYM, one, source="fmp")
        assert np.isfinite(store.read_stored_bars(SYM).loc[pd.Timestamp(D), "High"])

    def test_replace_all_still_writes_what_the_vendor_sent(self, db, monkeypatch):
        """Unchanged guard: a whole-history replace takes the vendor's rows."""
        _get(db, monkeypatch, _Provider(_bars(D)), D, 17, 30)
        HistoricalStore(db_path=db)._replace_all_bars(SYM, _bars(D, no_close=[D]), source="fmp")
        assert np.isnan(_stored_close(db, D))


class TestMissingLatestClose:
    def test_is_refetched_marked_with_the_last_real_date_and_heals(self, db, monkeypatch):
        provider = _Provider(_bars(D, no_close=[D]))
        _get(db, monkeypatch, provider, D, 17, 30)

        out = _get(db, monkeypatch, provider, D, 18)
        assert len(provider.calls) == 2 and provider.calls[1] < BACKFILL
        assert out.index[-1] == pd.Timestamp(D) and np.isnan(out["Close"].iloc[-1])
        assert out.attrs[STALE_BARS_ATTR] == D1

        provider.frame = _bars(D)
        healed = _get(db, monkeypatch, provider, D, 19)
        assert len(provider.calls) == 3
        assert healed["Close"].iloc[-1] == pytest.approx(provider.frame["Close"].iloc[-1], abs=1e-9)
        assert STALE_BARS_ATTR not in healed.attrs
        assert not np.isnan(_stored_close(db, D))

    @pytest.mark.parametrize("stored_at_eleven", [False, True])
    def test_a_finished_session_is_marked_stale_on_the_read_that_fetched_it(
        self, db, monkeypatch, stored_at_eleven
    ):
        provider = _Provider(_bars(D))
        if stored_at_eleven:
            _get(db, monkeypatch, provider, D, 11)
        provider.frame = _bars(D, no_close=[D])
        assert _get(db, monkeypatch, provider, D, 17).attrs[STALE_BARS_ATTR] == D1

    @pytest.mark.parametrize("readonly", [False, True])
    def test_is_marked_stale_when_the_vendor_is_down(self, db, monkeypatch, readonly):
        provider = _Provider(_bars(D, no_close=[D]))
        _get(db, monkeypatch, provider, D, 17, 30)
        provider.fail = True
        out = _get(db, monkeypatch, provider, D, 18, readonly=readonly)
        assert out.attrs[STALE_BARS_ATTR] == D1
        assert np.isnan(out["Close"].iloc[-1])

    def test_partial_mark_names_the_last_real_close(self, db, monkeypatch):
        """D-1 stored mid-session, then a D row with no close arrives."""
        provider = _Provider(_bars(D1))
        _get(db, monkeypatch, provider, D1, 11)
        provider.frame = _bars(D, n=1, no_close=[D])
        out = _get(db, monkeypatch, provider, D, 17)
        assert out.attrs[PARTIAL_BAR_ATTR] == D1

    def test_symbol_with_only_null_closes_is_not_backfilled_twice(self, db, monkeypatch):
        """Unchanged guard: ``close IS NOT NULL`` must fall back to MAX(date)."""
        provider = _Provider(_bars(D).assign(Close=NAN))
        _get(db, monkeypatch, provider, D, 17, 30)
        provider.frame = _bars(NEXT).assign(Close=NAN)
        _get(db, monkeypatch, provider, NEXT, 17)
        assert provider.calls[0] == BACKFILL
        assert len(provider.calls) == 2 and provider.calls[1] < BACKFILL


# ── Indicators, paper orders, parity, lookahead ──────────────────────────────


def _metrics(frame: pd.DataFrame) -> dict:
    return ProcessingEngine().calculate_technical_metrics({"S": frame.copy()})["S"]


def test_gap_is_not_turned_into_a_zero_return_in_realized_vol():
    frame = make_synthetic_ohlcv(120, seed=3)
    frame.iloc[-10, frame.columns.get_loc("Close")] = NAN
    assert np.isnan(_metrics(frame)["Realized_Vol_60D"])


def test_gap_is_not_turned_into_a_zero_return_in_rolling_beta():
    stock, spy = make_synthetic_ohlcv(80, seed=1), make_synthetic_ohlcv(80, seed=2)
    stock.iloc[40, stock.columns.get_loc("Close")] = NAN
    beta = calculate_rolling_beta(stock, spy, window=10)
    assert beta.iloc[40:51].isna().all()
    assert beta.iloc[51:].notna().all()


@pytest.mark.parametrize("latest_close_missing", [False, True])
def test_missing_latest_close_sizes_no_paper_order(monkeypatch, latest_close_missing):
    """Unchanged guard: the latest bar is kept, so the price stays missing and
    nothing is bought at yesterday's close. The ``False`` case shows the same
    path does submit when the close is there."""
    frame = make_synthetic_ohlcv(300, seed=5, end=D)
    if latest_close_missing:
        frame.iloc[-1, frame.columns.get_loc("Close")] = NAN
    with _yahoo(frame):
        served = YFinanceProvider().get_intraday_bars("AAPL", lookback_days=300)
    engine = ProcessingEngine()
    board = engine.compile_dashboard(engine.calculate_technical_metrics({"AAPL": served}), {}, {})
    board["Action Signal"], board["Kelly Target"] = "BUY", 0.1
    assert bool(np.isnan(board["Price"].iloc[0])) == latest_close_missing

    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    asyncio.run(main_orchestrator._execute_broker_orders(board, dry_run=False))
    assert [i.symbol for i in broker.submitted] == ([] if latest_close_missing else ["AAPL"])


def test_old_gap_gives_the_same_indicators_through_yfinance_as_through_fmp():
    frame = make_synthetic_ohlcv(400, seed=7, end=D)
    frame.index = pd.bdate_range(end=D, periods=400)
    gap = frame.index[-20]
    frame.loc[gap, "Close"] = NAN
    payload = [
        {"date": d.strftime("%Y-%m-%d"), "adjOpen": r.Open, "adjHigh": r.High, "adjLow": r.Low,
         "adjClose": None if d == gap else r.Close, "volume": r.Volume}
        for d, r in zip(frame.index, frame.itertuples())
    ]
    with _yahoo(frame):
        from_yahoo = YFinanceProvider().get_intraday_bars("S", lookback_days=300)
    with patch("data.fmp_client.historical_eod", lambda *a, **k: payload):
        from_fmp = FMPProvider("test-key").get_intraday_bars("S", lookback_days=300)

    pd.testing.assert_frame_equal(from_yahoo, from_fmp, check_freq=False)
    yahoo, fmp = _metrics(from_yahoo), _metrics(from_fmp)
    assert yahoo.keys() == fmp.keys()
    for key in yahoo:
        assert yahoo[key] == pytest.approx(fmp[key], abs=1e-5, nan_ok=True), key
    for key in ("Vol_50", "SMA_200", "RSI", "MACD_Line", "Realized_Vol_60D"):
        assert np.isfinite(yahoo[key]), key


def test_bars_and_indicators_up_to_t_ignore_later_bars_and_later_gaps():
    """Perturbation: t is a usable day with old gaps before it. (A gap ON the
    latest day is kept until a later bar exists, by design.)"""
    frame = make_synthetic_ohlcv(360, seed=11)
    close = frame.columns.get_loc("Close")
    frame.iloc[[100, 250, 318], close] = NAN
    t = frame.index[320]
    later = frame.copy()
    later.loc[later.index > t] *= 37.0
    later.iloc[[321, 322, 340, 358, 359], close] = NAN

    engine = ProcessingEngine()
    base = drop_interior_gaps(frame)
    perturbed = drop_interior_gaps(later)
    assert frame.index[318] not in base.index
    pd.testing.assert_frame_equal(base.loc[:t], perturbed.loc[:t], check_exact=True)
    pd.testing.assert_frame_equal(
        engine_indicator_frame(engine, base).loc[:t],
        engine_indicator_frame(engine, perturbed).loc[:t],
        check_exact=True,
    )
