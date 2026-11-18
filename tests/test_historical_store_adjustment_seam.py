"""Split / dividend seam in stored bars (HistoricalStore._get_bars_db_path).

After the first backfill each cycle fetches only ``max(delta_cal + 5, 7)`` days
and upserts them. Providers return bars adjusted AS OF TODAY (yfinance
``auto_adjust=True``, FMP dividend-adjusted), so after a split the fresh bars
are on a new basis while the stored history is on the old one: NVDA's 10:1
split showed a fake -89% day at the seam. The top-up now compares overlapping
closes and, if the basis moved, deletes the symbol's bars and re-backfills.
"""

import logging
import sqlite3
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from data.historical_store import HistoricalStore
from settings import settings


def _series(n_days: int, end: pd.Timestamp, close0: float = 1000.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=n_days)
    close = close0 + np.arange(n_days) * 1.0
    return pd.DataFrame(
        {"Open": close - 1, "High": close + 2, "Low": close - 2, "Close": close,
         "Volume": np.full(n_days, 1_000_000)},
        index=dates,
    )


class _SplitAwareProvider:
    """A fake provider that, like yfinance auto_adjust / FMP, returns the WHOLE
    requested window on today's adjustment basis: bars before ``split_date``
    are divided by ``ratio``."""

    source_name = "yfinance"

    def __init__(self, truth: pd.DataFrame, split_date=None, ratio: float = 1.0):
        self.truth = truth
        self.split_date = split_date
        self.ratio = ratio
        self.calls = []

    def get_intraday_bars(self, symbol, lookback_days):
        self.calls.append(lookback_days)
        start = pd.Timestamp.now().normalize() - pd.Timedelta(days=lookback_days)
        df = self.truth[self.truth.index >= start].copy()
        if self.split_date is not None:
            pre = df.index < self.split_date
            for c in ("Open", "High", "Low", "Close"):
                df.loc[pre, c] = df.loc[pre, c] / self.ratio
        return df


def _seed(store, df):
    """Seed bars as a previous cycle stored them. fetched_at = now, a later ET
    date than every seeded bar (all end >= 3 business days ago), so they hold
    final closes and are eligible for the overlap comparison."""
    store._upsert_bars("NVDA", df, source="yfinance")


def _stored_close(db):
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT date, close FROM price_bars WHERE symbol='NVDA' ORDER BY date"
        ).fetchall()
    return pd.Series([r[1] for r in rows], index=pd.to_datetime([r[0] for r in rows]))


@pytest.fixture
def setup(tmp_path):
    today = pd.Timestamp.now().normalize()
    truth = _series(300, end=today)                       # unadjusted "true" prices
    last_stored = today - pd.offsets.BDay(3)
    db = str(tmp_path / "seam.db")
    store = HistoricalStore(db_path=db)
    # Stored history: everything up to 3 business days ago, pre-split basis.
    _seed(store, truth[truth.index <= last_stored])
    return store, db, truth, today, last_stored


def test_split_triggers_full_rebackfill_and_removes_the_seam(setup, caplog):
    store, db, truth, today, last_stored = setup
    split_date = last_stored            # 10:1 split effective on the latest stored bar's date
    provider = _SplitAwareProvider(truth, split_date=split_date, ratio=10.0)

    with caplog.at_level(logging.INFO, logger="data.historical_store"):
        out = store.get_bars("NVDA", lookback_days=200, provider=provider)

    # Call 1 = the small top-up, call 2 = the full re-backfill (>= BARS_BACKFILL_DAYS).
    assert len(provider.calls) == 2
    assert provider.calls[0] < 30
    assert provider.calls[1] >= settings.BARS_BACKFILL_DAYS

    # Hand-worked: the bar before the split date was stored as 1000 + k and the
    # provider now reports (1000 + k) / 10 -> ratio 0.1, logged at INFO.
    msgs = [r.getMessage() for r in caplog.records if "adjustment basis moved" in r.getMessage()]
    assert msgs and "ratio 0.1" in msgs[0]
    assert all(r.levelno == logging.INFO for r in caplog.records if "adjustment basis moved" in r.getMessage())

    # No fake -90% day anywhere: every daily return equals the true series'
    # (+1 per day on ~1000-1300, i.e. < +0.2%), and the pre-split rows are
    # on the new basis.
    stored = _stored_close(db)
    rets = stored.pct_change().dropna()
    assert rets.min() > -0.01
    pre_day = stored.index[stored.index < split_date][-1]
    assert stored[pre_day] == pytest.approx(truth.loc[pre_day, "Close"] / 10.0)
    assert out["Close"].pct_change().dropna().min() > -0.01


def test_dividend_back_adjustment_triggers_rebackfill(setup):
    # A 0.5% dividend: every bar before the ex-date is multiplied by 0.995
    # (relative change 5e-3 >> 1e-4 tolerance).
    store, db, truth, today, last_stored = setup
    provider = _SplitAwareProvider(truth, split_date=last_stored, ratio=1 / 0.995)
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 2
    stored = _stored_close(db)
    pre_day = stored.index[stored.index < last_stored][-1]
    assert stored[pre_day] == pytest.approx(truth.loc[pre_day, "Close"] * 0.995)


def test_unchanged_basis_is_a_plain_incremental_top_up(setup):
    store, db, truth, today, last_stored = setup
    provider = _SplitAwareProvider(truth)                 # same basis as stored
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 1                       # no re-backfill
    stored = _stored_close(db)
    assert stored.index.max() == truth.index.max()
    assert stored[today] == truth.loc[today, "Close"]


def test_difference_within_tolerance_is_not_a_basis_change(setup):
    # A 5e-5 relative wobble (below the 1e-4 tolerance) is not a re-basing.
    store, db, truth, today, last_stored = setup
    provider = _SplitAwareProvider(truth, split_date=last_stored + pd.Timedelta(days=1),
                                   ratio=1 / (1 - 5e-5))
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 1


def test_no_overlap_takes_the_safe_full_rebackfill(setup):
    store, db, truth, today, last_stored = setup

    class _GapProvider(_SplitAwareProvider):
        def get_intraday_bars(self, symbol, lookback_days):
            df = super().get_intraday_bars(symbol, lookback_days)
            if len(self.calls) == 1:          # the top-up: only bars AFTER the stored max
                return df[df.index > last_stored]
            return df

    provider = _GapProvider(truth)
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 2
    assert provider.calls[1] >= settings.BARS_BACKFILL_DAYS


def test_provisional_same_day_bar_is_not_compared(tmp_path):
    """A bar stored while its session was open (fetched on its own ET date)
    holds a provisional close; its revision to the final close must not look
    like a basis change."""
    today = pd.Timestamp.now().normalize()
    truth = _series(300, end=today)
    last_stored = today - pd.offsets.BDay(3)
    store = HistoricalStore(db_path=str(tmp_path / "prov.db"))
    _seed(store, truth[truth.index <= last_stored])
    # Make the last stored bar provisional: different close, fetched on its own date (midday ET).
    fetched_same_day = (pd.Timestamp(last_stored.date()).tz_localize("America/New_York")
                        + pd.Timedelta(hours=12)).tz_convert("UTC").isoformat()
    with sqlite3.connect(store._db_path) as conn:
        conn.execute(
            "UPDATE price_bars SET close = close * 0.97, fetched_at = ? WHERE date = ?",
            (fetched_same_day, last_stored.strftime("%Y-%m-%d")),
        )
    provider = _SplitAwareProvider(truth)
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 1
    assert _stored_close(store._db_path)[last_stored] == truth.loc[last_stored, "Close"]


def test_empty_rebackfill_keeps_history_and_writes_no_seam(setup):
    store, db, truth, today, last_stored = setup
    before = _stored_close(db)

    class _FullFetchFails(_SplitAwareProvider):
        def get_intraday_bars(self, symbol, lookback_days):
            df = super().get_intraday_bars(symbol, lookback_days)
            return df if len(self.calls) == 1 else df.iloc[0:0]

    provider = _FullFetchFails(truth, split_date=last_stored, ratio=10.0)
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    assert len(provider.calls) == 2
    after = _stored_close(db)
    pd.testing.assert_series_equal(before, after)     # untouched, no new-basis rows


def test_rebackfill_does_not_shrink_a_longer_stored_span(tmp_path):
    today = pd.Timestamp.now().normalize()
    truth = _series(900, end=today)                       # ~3.5 years of bars
    last_stored = today - pd.offsets.BDay(3)
    store = HistoricalStore(db_path=str(tmp_path / "long.db"))
    _seed(store, truth[truth.index <= last_stored])
    provider = _SplitAwareProvider(truth, split_date=last_stored, ratio=2.0)
    store.get_bars("NVDA", lookback_days=200, provider=provider)
    span_days = (today - truth.index.min()).days
    assert provider.calls[1] >= span_days
    assert _stored_close(store._db_path).index.min() == truth.index.min()


def test_readonly_store_branch_is_unchanged(setup):
    """A readonly store still live-fetches lookback_days directly and never
    attempts the comparison or a write."""
    store, db, truth, today, last_stored = setup
    ro = HistoricalStore(db_path=db, readonly=True)
    provider = _SplitAwareProvider(truth, split_date=last_stored, ratio=10.0)
    out = ro.get_bars("NVDA", lookback_days=60, provider=provider)
    assert provider.calls == [60]
    assert not out.empty
