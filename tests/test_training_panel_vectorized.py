"""The vectorized training-panel builder matches the per-date reference.

``build_training_panel`` used to call ``_pit_ticker_row(close.loc[index < d])``
and one ``get_fundamentals_asof`` query for every (date, ticker) pair (93 s for
100 tickers x 3,000 bars). It now computes each ticker's price features once
(``_pit_price_features``) and reads each symbol's fundamentals once
(``_PitFundamentalsLookup``). These tests pin that the numbers are unchanged
and still lookahead-free, and pin the new as_of (write-date) guard on the PIT
fundamentals read.
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from data.historical_store import HistoricalStore
from ml import training_data as td


def _close(seed=0, n=700, nan_every=None, start="2019-01-01"):
    idx = pd.bdate_range(start, periods=n)
    rng = np.random.default_rng(seed)
    c = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.02, n))), index=idx)
    if nan_every:
        c.iloc[::nan_every] = np.nan
    return c


def _reference(close, dates):
    rows = {}
    for d in dates:
        prior = close.loc[close.index < d]
        if prior.empty:
            continue
        r = td._pit_ticker_row(prior)
        rows[d] = {k: r[k] for k in td._PRICE_FEATURE_COLS}
    return pd.DataFrame.from_dict(rows, orient="index")[list(td._PRICE_FEATURE_COLS)]


@pytest.mark.parametrize("nan_every", [None, 37])
def test_price_features_match_per_date_reference(nan_every):
    close = _close(seed=4, nan_every=nan_every)
    # Dates before the first bar, on bars, between bars and after the last bar.
    dates = pd.DatetimeIndex(
        [pd.Timestamp("2018-12-01")]
        + list(close.index[::7])
        + [close.index[-1] + pd.Timedelta(days=3)]
    )
    got = td._pit_price_features(close, dates)
    want = _reference(close, dates)
    assert list(got.index) == list(want.index)
    pd.testing.assert_frame_equal(got, want, check_exact=False, rtol=1e-12, atol=0.0, check_freq=False)


def test_flat_series_rsi_edge_cases_match():
    close = pd.Series(50.0, index=pd.bdate_range("2020-01-01", periods=300))
    dates = close.index[[1, 3, 20, 299]]
    pd.testing.assert_frame_equal(
        td._pit_price_features(close, dates), _reference(close, dates), check_freq=False
    )


def test_price_features_are_lookahead_free():
    close = _close(seed=9)
    dates = close.index[300::10]
    base = td._pit_price_features(close, dates)
    cut = close.index[500]
    mutated = close.copy()
    mutated.loc[mutated.index >= cut] *= 3.0
    after = td._pit_price_features(mutated, dates)
    past = base.index <= cut  # rows dated <= cut only use bars < cut
    pd.testing.assert_frame_equal(base[past], after[past], check_freq=False)
    assert not base[~past].equals(after[~past])


def test_panel_equals_per_date_build(monkeypatch):
    """Whole-panel check: the new build == the old per-date loop."""
    closes = {f"T{i}": _close(seed=i, n=500 + 40 * i) for i in range(4)}
    idx = sorted(set().union(*[c.index for c in closes.values()]))

    class _Engine:
        def fetch_technical_raw(self, tickers):
            return {
                t: pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1e6})
                for t, c in closes.items() if t in tickers
            }

    monkeypatch.setattr(td, "_load_all_paper_orders", lambda: pd.DataFrame())
    monkeypatch.setattr(td, "_load_all_paper_closed_trades", lambda: pd.DataFrame())
    start, end = idx[300], idx[-30]
    X, y, t1, ph = td.build_training_panel(
        start, end, list(closes), data_engine=_Engine(), horizon_days=5,
        step_days=3, historical_store=False,
    )

    # Labels and t1: the old per-event loops, reproduced.
    from ml.feature_engineering import build_forward_return_ranks
    kept = pd.DatetimeIndex(sorted(set(X.index.get_level_values(0))))
    ranks = build_forward_return_ranks(ph, kept, horizon_days=5)
    y_ref = pd.Series(np.nan, index=X.index, name="fwd_return_rank")
    t1_ref = pd.Series(pd.NaT, index=X.index, name="t1")
    for (dt, ticker) in X.index:
        if dt in ranks.index and ticker in ranks.columns:
            y_ref.loc[(dt, ticker)] = ranks.loc[dt, ticker]
        loc = ph.index.get_loc(dt)
        if loc + 5 < len(ph.index):
            t1_ref.loc[(dt, ticker)] = ph.index[loc + 5]
    pd.testing.assert_series_equal(y, y_ref)
    pd.testing.assert_series_equal(t1, t1_ref)

    # Old path, reproduced: per-date _pit_ticker_row on the strict prefix.
    for (date, ticker), row in X.sample(40, random_state=0).iterrows():
        prior = closes[ticker].loc[closes[ticker].index < date]
        ref = td._pit_ticker_row(prior)
        for col in ("ROC_12M", "ROC_6M", "RSI", "RSI_2"):
            if col in X.columns:
                a, b = row[col], ref[col]
                assert (math.isnan(a) and math.isnan(b)) or a == pytest.approx(b, rel=1e-12), (col, date, ticker)


class TestPitFundamentals:
    def _store(self, tmp_path):
        store = HistoricalStore(db_path=str(tmp_path / "pit.db"))
        store.upsert_fundamentals_pit("AAPL", {"pe_ratio": 10.0, "roe": 0.1, "operating_margin": 0.3},
                                      {}, report_date="2019-10-30", source="edgar")
        store.upsert_fundamentals_pit("AAPL", {"pe_ratio": 15.0, "pb_ratio": 2.0, "market_cap": 1e9},
                                      {}, report_date="2020-01-30", source="edgar")
        return store

    def test_lookup_matches_per_date_query(self, tmp_path):
        store = self._store(tmp_path)
        lookup = td._PitFundamentalsLookup(store, "AAPL")
        for day in pd.date_range("2019-10-01", "2020-03-01", freq="6D"):
            want = td._pit_fundamentals_for_symbol("AAPL", day, store)
            got = lookup.asof(day)
            assert got.keys() == want.keys()
            for k in got:
                assert (math.isnan(got[k]) and math.isnan(want[k])) or got[k] == want[k], (day, k)

    def test_a_snapshot_written_later_is_not_visible_earlier(self, tmp_path):
        """A daily snapshot fetched on 2020-03-01 whose payload names an older
        quarter end (report_date 2019-12-31) carries 2020-03-01's ratios: it
        must not answer a 2020-01-15 decision."""
        store = self._store(tmp_path)
        with closing(sqlite3.connect(str(tmp_path / "pit.db"))) as c, c:
            c.execute(
                "INSERT INTO fundamentals_history (symbol, as_of, pe_ratio, report_date, source, fetched_at) "
                "VALUES ('AAPL', '2020-03-01', 99.0, '2019-12-31', 'yahoo_computed', '2020-03-01T12:00:00')"
            )
        jan = datetime(2020, 1, 15, tzinfo=timezone.utc)
        assert store.get_fundamentals_asof("AAPL", jan)["pe_ratio"] == 10.0
        assert td._PitFundamentalsLookup(store, "AAPL").asof(jan)["earnings_yield"] == pytest.approx(0.1)
        mar = datetime(2020, 3, 2, tzinfo=timezone.utc)
        # On/after its write date it is eligible; the 2020-01-30 filing is newer.
        assert store.get_fundamentals_asof("AAPL", mar)["pe_ratio"] == 15.0
