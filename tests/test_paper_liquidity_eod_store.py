"""``paper_liquidity._fetch_daily_bars`` reads the FMP EOD bar store between
``price_bars`` and the provider (paper-lab fill-day fix, 2026-12-02: 201 of 975
lab orders re-downloaded bars the nightly lab scheduler already held).

Real ``EodBarStore`` on a tmp database, seeded offline through the store's own
``ensure`` over ``tests/_eod_bar_store_fakes.py::FakeVendor`` (the same pattern as
``tests/test_eod_bar_store_lookahead.py``). Nothing here touches the network or the
real ``LOCAL_DATA_ROOT``.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

import data.eod_bar_store as ebs
import data.historical_store as hs
import data.market_data as md
import execution.paper_liquidity as pl
from settings import settings
from tests._eod_bar_store_fakes import install_fake_vendor, make_bars, pin_clock, et

pytestmark = pytest.mark.real_paper_liquidity

DIV = ebs.RETURNS_VARIANT
ET = ZoneInfo("America/New_York")
#: A Wednesday, mid-session: the liquidity window ends Tuesday 2026-12-01.
TODAY = datetime(2026, 12, 2, 10, 30, tzinfo=ET)
END = "2026-12-01"
SEED_START = "2026-09-01"
SYM = "LABX"


class _Provider:
    def __init__(self, frame=None):
        self.calls, self.frame = [], frame

    def get_daily_bars_between(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        return self.frame


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A tmp store, a recording provider, an empty ``price_bars`` and a pinned ET date."""
    store = ebs.EodBarStore(db_path=tmp_path / "fmp_eod_bars.db")
    vendor = install_fake_vendor(monkeypatch)
    provider = _Provider(frame=make_bars("2026-10-01", END, seed=9).assign(Volume=7.0))
    monkeypatch.setattr(pl, "_et_today", lambda: TODAY)
    monkeypatch.setattr(md, "get_provider", lambda: provider)
    monkeypatch.setattr(ebs, "get_store", lambda: store)
    monkeypatch.setattr(settings, "EOD_BAR_STORE_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_BARS_ADJUSTMENT", DIV)
    monkeypatch.setattr(hs.HistoricalStore, "read_stored_bars",
                        lambda self, symbol, lookback_days=3650: pd.DataFrame())
    return type("Env", (), {"store": store, "vendor": vendor, "provider": provider,
                            "mp": monkeypatch, "db": tmp_path / "fmp_eod_bars.db"})


def _seed(env, symbol=SYM, *, start=SEED_START, end=END, clock=None, frame=None, seed=1):
    """Store ``symbol``'s FMP bars through ``end`` as a nightly job would."""
    frame = frame if frame is not None else make_bars(start, end, seed=seed, base=40.0)
    env.vendor.set(DIV, symbol, frame)
    pin_clock(env.mp, clock or et(2026, 12, 2, 2, 30))
    m = env.store.ensure(object(), [symbol], [DIV], start, end)
    assert m.complete, m.incomplete
    return frame


def _expected(frame, end=END):
    """ADV and daily volatility, computed independently of the module under test."""
    f = frame[frame.index <= pd.Timestamp(end)].tail(pl.ADV_SESSIONS + 1)
    adv = float(f["Volume"].tail(pl.ADV_SESSIONS).mean())
    dvol = float(np.log(f["Close"]).diff().dropna().std(ddof=1))
    return adv, dvol


def test_lab_symbol_missing_from_price_bars_but_in_the_store_makes_no_provider_call(env):
    frame = _seed(env)
    fmp_calls = len(env.vendor.calls)

    bars = pl._fetch_daily_bars(SYM)
    info = pl.get_liquidity(SYM)

    assert env.provider.calls == []
    assert len(env.vendor.calls) == fmp_calls            # the read made no FMP request either
    assert bars.index.max() == pd.Timestamp(END)
    adv, dvol = _expected(frame)
    assert info.adv_shares == pytest.approx(adv) and info.adv_source == "daily_bars"
    assert info.daily_vol == pytest.approx(dvol)
    assert info.adv_sessions == pl.ADV_SESSIONS


def _leaky_store_read(symbol, start, end):
    """A deliberately leaky tier: reads through the store's own newest date
    instead of stopping at the window's end."""
    store = ebs.get_store()
    cov = store.coverage(DIV, symbol)
    return store.read(symbol, DIV, start.isoformat(), cov.checked_through)


def _through_future_store(env, *, perturb):
    """The store holds bars up to 2026-12-04, three sessions after ``end``; with
    ``perturb`` every bar dated after ``end`` is scrambled."""
    frame = make_bars(SEED_START, "2026-12-04", seed=3, base=40.0)
    if perturb:
        rng = np.random.default_rng(11)
        after = frame.index > pd.Timestamp(END)
        frame.loc[after, ["Open", "High", "Low", "Close"]] *= rng.uniform(0.5, 1.5, (int(after.sum()), 1))
        frame.loc[after, "Volume"] *= 50
    _seed(env, frame=frame, end="2026-12-04", clock=et(2026, 12, 5, 8, 0))
    return pl._fetch_daily_bars(SYM)


def _leaks(tmp_path, monkeypatch, tier=None):
    """True when scrambling the bars after ``end`` changes what the liquidity read gets."""
    results = []
    for i, perturb in enumerate((False, True)):
        e_store = ebs.EodBarStore(db_path=tmp_path / f"leak{i}.db")
        vendor = install_fake_vendor(monkeypatch)
        monkeypatch.setattr(ebs, "get_store", lambda s=e_store: s)
        env = type("E", (), {"store": e_store, "vendor": vendor, "mp": monkeypatch})
        if tier is not None:
            monkeypatch.setattr(pl, "_eod_store_daily_bars", tier)
        results.append(_through_future_store(env, perturb=perturb))
    a, b = results
    # Not vacuous: a tier was reached and answered both times.
    assert a is not None and len(a) > pl.MIN_SESSIONS and b is not None and len(b) > pl.MIN_SESSIONS
    try:
        pd.testing.assert_frame_equal(a, b, check_exact=True)
    except AssertionError:
        return True
    return pl._from_bars(a) != pl._from_bars(b)


def test_bars_after_the_window_end_never_reach_the_liquidity_read(env, tmp_path, monkeypatch):
    """Mutate the future, assert the past is bit-identical (CLAUDE.md lookahead rule)."""
    assert _leaks(tmp_path, monkeypatch) is False
    assert env.provider.calls == []
    # And the window really ends at `end`: the store held bars to 12-04.
    served = _through_future_store(env, perturb=False)
    assert served.index.max() == pd.Timestamp(END)


def test_the_perturbation_test_catches_a_leaky_tier(env, tmp_path, monkeypatch):
    """Mutation check: a tier that reads through the store's newest bar fails the same assertion."""
    assert _leaks(tmp_path, monkeypatch, tier=_leaky_store_read) is True


def test_a_weekend_end_is_served_from_a_store_checked_through_friday(env):
    """Monday's window ends Sunday 12-06; the store is checked through Friday 12-04."""
    frame = _seed(env, end="2026-12-04", clock=et(2026, 12, 5, 8, 0))
    env.mp.setattr(pl, "_et_today", lambda: datetime(2026, 12, 7, 10, 30, tzinfo=ET))
    bars = pl._fetch_daily_bars(SYM)
    assert env.provider.calls == []
    assert bars.index.max() == pd.Timestamp("2026-12-04")
    assert pl._from_bars(bars)[0] == pytest.approx(_expected(frame, "2026-12-04")[0])


def test_price_bars_still_answers_first_and_the_store_is_not_opened(env):
    good = make_bars("2026-10-01", END, seed=5).assign(Volume=3.0)
    env.mp.setattr(hs.HistoricalStore, "read_stored_bars", lambda self, symbol, lookback_days=3650: good)
    env.mp.setattr(ebs, "get_store", lambda: (_ for _ in ()).throw(AssertionError("store opened")))
    bars = pl._fetch_daily_bars(SYM)
    assert float(bars["Volume"].iloc[-1]) == 3.0 and env.provider.calls == []


def test_same_bars_give_the_same_liquidity_from_either_store(env):
    """ADV and volatility are unchanged by which store serves the frame."""
    frame = _seed(env)
    env.mp.setattr(hs.HistoricalStore, "read_stored_bars", lambda self, symbol, lookback_days=3650: frame)
    start = pd.Timestamp(END).date() - pd.Timedelta(days=pl._BARS_LOOKBACK_CALENDAR_DAYS)
    end = pd.Timestamp(END).date()
    via_price_bars = pl._stored_daily_bars(SYM, start, end)
    via_eod_store = pl._eod_store_daily_bars(SYM, start, end)
    assert via_price_bars is not None and via_eod_store is not None
    assert pl._from_bars(via_price_bars) == pl._from_bars(via_eod_store)


def _provider_answers(env):
    bars = pl._fetch_daily_bars(SYM)
    assert len(env.provider.calls) == 1
    assert float(bars["Volume"].iloc[-1]) == 7.0


def test_no_store_file_falls_through_and_creates_nothing(env):
    assert not env.db.exists()
    _provider_answers(env)
    assert not env.db.exists() and not env.db.parent.joinpath(ebs.LOCKS_DIRNAME).exists()


def test_symbol_not_in_the_store_falls_through(env):
    _seed(env, "OTHER")
    _provider_answers(env)


def test_rescale_pending_symbol_is_not_served(env):
    _seed(env)
    with closing(sqlite3.connect(str(env.db))) as c, c:
        c.execute("UPDATE eod_coverage SET status = ? WHERE symbol = ?", (ebs.STATUS_RESCALE_PENDING, SYM))
    _provider_answers(env)


def test_store_bars_older_than_the_freshness_rule_fall_through(env):
    _seed(env, end="2026-11-20", clock=et(2026, 11, 21, 8, 0))  # last bar 11 days before END
    _provider_answers(env)


def test_too_few_stored_sessions_fall_through(env):
    _seed(env, start="2026-11-20", end=END)  # 7 sessions < MIN_SESSIONS + 1
    _provider_answers(env)


def test_a_non_returns_bars_adjustment_keeps_the_provider(env):
    _seed(env)
    env.mp.setattr(settings, "FMP_BARS_ADJUSTMENT", "full")
    _provider_answers(env)


def test_disabled_store_keeps_the_provider(env):
    _seed(env)
    env.mp.setattr(settings, "EOD_BAR_STORE_ENABLED", False)
    _provider_answers(env)


def test_store_error_falls_through(env):
    _seed(env)
    env.mp.setattr(ebs, "get_store", lambda: (_ for _ in ()).throw(RuntimeError("db locked")))
    _provider_answers(env)


# ---------------------------------------------------------------------------
# Batch review 18 br001: imported dividend-adjusted history has Volume=NaN.
# ---------------------------------------------------------------------------

RAW = ebs.UNIVERSE_VARIANT


def _seed_nan_volume(env, *, raw=True, split_on=None, symbol=SYM):
    """The imported-history shape: the adjusted frame has NO volume, the
    non-split-adjusted frame has the traded volume. ``split_on`` makes the raw
    close jump by 2x on that session (a 2:1 reverse split in as-traded terms)."""
    adj = make_bars(SEED_START, END, seed=1, base=40.0).assign(Volume=np.nan)
    env.vendor.set(DIV, symbol, adj)
    variants = [DIV]
    raw_frame = None
    if raw:
        raw_frame = make_bars(SEED_START, END, seed=1, base=40.0)  # real volumes
        factor = pd.Series(1.015, index=raw_frame.index)             # dividend-sized, constant
        if split_on is not None:
            factor[factor.index >= pd.Timestamp(split_on)] = 1.015 * 2.0
        raw_frame["Close"] = raw_frame["Close"] * factor
        env.vendor.set(RAW, symbol, raw_frame)
        variants.append(RAW)
    pin_clock(env.mp, et(2026, 12, 2, 2, 30))
    m = env.store.ensure(object(), [symbol], variants, SEED_START, END)
    assert m.complete, m.incomplete
    return adj, raw_frame


def test_nan_volume_adjusted_frame_takes_adv_from_the_raw_variant_when_no_split(env):
    _adj, raw = _seed_nan_volume(env)
    env.mp.setattr(pl, "_fetch_profile", lambda s: {"averageVolume": 123456789.0, "marketCap": 1e9})
    info = pl.get_liquidity(SYM)
    assert env.provider.calls == []
    expected = float(raw[raw.index <= pd.Timestamp(END)]["Volume"].tail(pl.ADV_SESSIONS).mean())
    assert info.adv_source == "daily_bars"                      # not the profile's 3-month average
    assert info.adv_shares == pytest.approx(expected)
    assert info.adv_sessions == pl.ADV_SESSIONS
    assert any("non-split-adjusted" in n for n in info.notes)   # the basis is tagged
    # volatility still comes from the dividend-adjusted closes
    adj_close = make_bars(SEED_START, END, seed=1, base=40.0)
    f = adj_close[adj_close.index <= pd.Timestamp(END)].tail(pl.ADV_SESSIONS + 1)
    assert info.daily_vol == pytest.approx(float(np.log(f["Close"]).diff().dropna().std(ddof=1)))


def test_a_split_in_the_window_falls_through_to_the_provider(env):
    _seed_nan_volume(env, split_on="2026-11-20")
    _provider_answers(env)


def test_a_split_before_the_window_still_serves_the_raw_volume(env):
    """Only the ADV_SESSIONS window matters: an old split does not block."""
    _seed_nan_volume(env, split_on="2026-09-10")
    bars = pl._fetch_daily_bars(SYM)
    assert env.provider.calls == []
    assert pl._from_bars(bars)[0] is not None


def test_nan_volume_with_no_raw_variant_falls_through_to_the_provider(env):
    _seed_nan_volume(env, raw=False)
    _provider_answers(env)


def test_raw_variant_with_too_few_volume_sessions_falls_through(env):
    _adj, raw = _seed_nan_volume(env)
    raw_vol = raw.copy()
    raw_vol.loc[raw_vol.index[:-5], "Volume"] = np.nan          # only 5 sessions keep a volume
    env.mp.setattr(ebs.EodBarStore, "read", _read_with_raw_override(raw_vol))
    _provider_answers(env)


def _read_with_raw_override(raw_vol):
    real = ebs.EodBarStore.read

    def read(self, symbol, variant, start, end, **kw):
        out = real(self, symbol, variant, start, end, **kw)
        if variant == RAW:
            out = raw_vol.reindex(out.index).copy()
        return out

    return read


def test_complete_adjusted_volume_never_opens_the_raw_variant(env):
    _seed(env)
    real = ebs.EodBarStore.read
    seen = []

    def spy(self, symbol, variant, *a, **kw):
        seen.append(variant)
        return real(self, symbol, variant, *a, **kw)

    env.mp.setattr(ebs.EodBarStore, "read", spy)
    pl._fetch_daily_bars(SYM)
    assert seen == [DIV]
