"""data/eod_bar_store.py is lookahead-free (CLAUDE.md: perturb the future,
assert the past is bit-identical; plan section 8).

FMP's bars after T are perturbed: reads through T, and the indicators the
store's consumers compute through T (SMA, RSI, Aroon, the lab's universe rule
and the L5 ``losers`` / L6 ``low_vol`` schedules), stay bit-identical. A
re-adjustment (a common-ratio rescale) leaves returns equal within 1e-12, and
the store path equals the legacy parse of the same payload.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from data import eod_bar_store as ebs
from tests._eod_bar_store_fakes import et, install_fake_vendor, make_bars, pin_clock, to_payload

DIV, RAW = ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT
START, T, END = "2024-06-03", "2026-10-30", "2026-11-20"
NEXT_SESSION = "2026-11-02"  # the session after T
SYMBOLS = ["SPY", "AAA", "BBB", "CCC", "DDD", "EEE"]


def _truth() -> dict:
    out = {}
    for i, s in enumerate(SYMBOLS):
        b = make_bars(START, END, seed=200 + i, base=20.0 + 15 * i)
        out[(DIV, s)] = b
        raw = b.copy()
        raw[["Open", "High", "Low", "Close"]] = (raw[["Open", "High", "Low", "Close"]] * 1.01).round(4)
        out[(RAW, s)] = raw
    return out


def _perturb_after(bars: dict, day: str, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    out = {}
    for k, f in bars.items():
        g = f.copy()
        after = g.index > pd.Timestamp(day)
        g.loc[after, ["Open", "High", "Low", "Close"]] *= rng.uniform(0.5, 1.5, (int(after.sum()), 1))
        g.loc[after, "Volume"] *= 3
        out[k] = g
    return out


def _load(store, vendor, bars, monkeypatch, when) -> None:
    vendor.bars = dict(bars)
    pin_clock(monkeypatch, when)
    m = store.ensure(object(), SYMBOLS, [DIV, RAW], START, when.date().isoformat())
    assert m.complete, m.incomplete


def _data_through(store, end: str) -> dict:
    return {"adj_close": store.read_wide(SYMBOLS, DIV, START, end),
            "raw_close": store.read_wide(SYMBOLS, RAW, START, end),
            "raw_volume": store.read_wide(SYMBOLS, RAW, START, end, column="Volume").fillna(0.0)}


def _indicators(store, end: str) -> dict:
    from scripts import lab_backtest as bt
    from scripts.refresh_validations import _aroon_up_down
    from validation import lab_price_books as lpb

    out = {}
    for s in SYMBOLS:
        f = store.read(s, DIV, START, end)
        out[f"sma20:{s}"] = f["Close"].rolling(20).mean()
        up, down = _aroon_up_down(f["High"], f["Low"])
        out[f"aroon:{s}"] = up - down
        try:
            import pandas_ta as ta

            out[f"rsi14:{s}"] = ta.rsi(f["Close"], length=14)
        except ImportError:  # pragma: no cover - pandas_ta is in requirements.txt
            pass
    data = _data_through(store, end)
    u = bt.price_universe(data, set(), None)
    out["universe"] = {k: tuple(v) for k, v in u["universe"].items()}
    adj = data["adj_close"].reindex(u["calendar"])
    # The registered rule holds at least 50 names, which with these 6 symbols is every
    # one of them, whatever the prices. A floor of 2 makes the picks depend on returns.
    out["losers"] = lpb.l5_schedules(adj, u["universe"], lpb.L5Params(min_names=2))["losers"]
    out["low_vol"] = lpb.l6_schedules(adj, u["universe"])["low_vol"]
    return out


def _decided_by(indicators: dict, day: str, next_session: str) -> dict:
    """The part of ``indicators`` settled on ``day``: values and universes dated up to it, and
    books filled up to the session after it (a book is chosen the session before it is filled)."""
    out = {}
    for k, v in indicators.items():
        if isinstance(v, pd.Series):
            out[k] = v.loc[:day]
        else:
            last = pd.Timestamp(next_session if k in ("losers", "low_vol") else day)
            out[k] = {d: w for d, w in v.items() if pd.Timestamp(d) <= last}
    return out


def _assert_identical(a: dict, b: dict) -> None:
    assert a.keys() == b.keys()
    for k in a:
        if isinstance(a[k], pd.Series):
            pd.testing.assert_series_equal(a[k], b[k], check_exact=True)
        else:
            assert a[k] == b[k], k


def test_future_perturbation_leaves_reads_and_indicators_through_t_bit_identical(tmp_path, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    truth = _truth()
    bumped = _perturb_after(truth, T)

    a = ebs.EodBarStore(db_path=tmp_path / "a.db")
    _load(a, vendor, truth, monkeypatch, et(2026, 11, 20, 20))
    b = ebs.EodBarStore(db_path=tmp_path / "b.db")  # cold through T, then a top-up into the perturbed future
    _load(b, vendor, truth, monkeypatch, et(2026, 10, 30, 20))
    _load(b, vendor, bumped, monkeypatch, et(2026, 11, 20, 20))
    c = ebs.EodBarStore(db_path=tmp_path / "c.db")  # cold on the perturbed vendor
    _load(c, vendor, bumped, monkeypatch, et(2026, 11, 20, 20))

    for other in (b, c):
        for v in (DIV, RAW):
            for s in SYMBOLS:
                pd.testing.assert_frame_equal(a.read(s, v, START, T), other.read(s, v, START, T), check_exact=True)
    # Computed on ALL the bars, future included: cutting the bars to T first would hide a
    # lookahead inside an indicator or a schedule.
    wa, wb, wc = (_indicators(s, END) for s in (a, b, c))
    ia = _decided_by(wa, T, NEXT_SESSION)
    assert len(ia["universe"]) > 3 and ia["losers"] and ia["low_vol"]
    _assert_identical(ia, _decided_by(wb, T, NEXT_SESSION))
    _assert_identical(ia, _decided_by(wc, T, NEXT_SESSION))
    # ...and the future really differs, so the test can fail.
    assert not a.read("AAA", DIV, T, END).equals(c.read("AAA", DIV, T, END))
    assert any(not wa[k].equals(wc[k]) for k in wa if isinstance(wa[k], pd.Series))


def test_a_readjustment_leaves_returns_within_1e_12(tmp_path, monkeypatch):
    vendor = install_fake_vendor(monkeypatch)
    truth = _truth()
    store = ebs.EodBarStore(db_path=tmp_path / "s.db")
    _load(store, vendor, {k: f.loc[:"2026-11-19"] for k, f in truth.items()}, monkeypatch, et(2026, 11, 19, 20))
    before = store.read("AAA", DIV, START, "2026-11-19")["Close"].pct_change()
    epoch = store.coverage(DIV, "AAA").adjustment_epoch
    rescaled = {k: f.copy() for k, f in truth.items()}
    for f in rescaled.values():
        f.loc[:"2026-11-19", ["Open", "High", "Low", "Close"]] *= 0.9875  # an ex-dividend on 11-20
    _load(store, vendor, rescaled, monkeypatch, et(2026, 11, 20, 20))
    assert store.coverage(DIV, "AAA").adjustment_epoch != epoch
    after = store.read("AAA", DIV, START, "2026-11-19")["Close"].pct_change()
    assert np.nanmax(np.abs(after.to_numpy() - before.to_numpy())) < 1e-12


def test_store_path_equals_the_legacy_parse(tmp_path, monkeypatch):
    from data.market_data import _fmp_bars_payload_to_df

    vendor = install_fake_vendor(monkeypatch)
    truth = _truth()
    store = ebs.EodBarStore(db_path=tmp_path / "s.db")
    _load(store, vendor, truth, monkeypatch, et(2026, 11, 20, 20))
    for s in ("SPY", "CCC"):
        legacy = _fmp_bars_payload_to_df(to_payload(truth[(DIV, s)]))
        legacy.index = pd.DatetimeIndex(legacy.index).normalize()
        legacy = legacy.sort_index()
        pd.testing.assert_frame_equal(store.read(s, DIV, START, END), legacy, check_exact=True, check_names=False,
                                      check_freq=False)


@pytest.mark.parametrize("variant", [DIV, RAW])
def test_reads_never_serve_a_bar_after_end(tmp_path, monkeypatch, variant):
    vendor = install_fake_vendor(monkeypatch)
    store = ebs.EodBarStore(db_path=tmp_path / "s.db")
    _load(store, vendor, _truth(), monkeypatch, et(2026, 11, 20, 20))
    assert store.read("AAA", variant, START, T).index.max() == pd.Timestamp(T)
    assert store.read_wide(SYMBOLS, variant, START, T).index.max() == pd.Timestamp(T)
