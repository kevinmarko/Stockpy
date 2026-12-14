"""Google Trends review fixes (agent D): degenerate-seam guard in the stitcher
and the bulk stitched-series read behind the dashboard ASVI step and the terms
view."""
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import event

from data.trends_stitcher import ASVICalculator, DegenerateSeamError, GoogleTrendsStitcher
from data.trends_store import TrendsStore
from data.trends_view import build_terms_view
from pipeline.production_steps import _apply_google_trends_asvi
from settings import settings

NOW = datetime(2026, 11, 20, 12, 0)
FRESH = NOW - timedelta(hours=1)


def _win(start, end, value=None, rng=None):
    idx = pd.date_range(start, end, freq="D")
    if value is not None:
        return pd.Series(float(value), index=idx)
    return pd.Series(20.0 + rng.random(len(idx)) * 30.0, index=idx)


def _chain(zero_seam=None, seed=0, n=5):
    """n windows, 90 days each with 30 days overlap. ``zero_seam`` = index i
    makes the overlap of window i with window i+1 all zero on both sides."""
    rng = np.random.default_rng(seed)
    start = pd.Timestamp("2025-01-01")
    out = []
    for i in range(n):
        a = start + pd.Timedelta(days=60 * i)
        s = _win(a, a + pd.Timedelta(days=89), rng=rng)
        out.append(s)
    if zero_seam is not None:
        ov = out[zero_seam].index.intersection(out[zero_seam + 1].index)
        out[zero_seam] = out[zero_seam].copy()
        out[zero_seam].loc[ov] = 0.0
    return out


# ── stitcher ────────────────────────────────────────────────────────────────


def test_metadata_flags_degenerate_and_keeps_other_keys():
    a = _win("2026-01-01", "2026-03-31", value=0.0)
    b = _win("2026-03-15", "2026-06-30", value=5.0)
    meta = GoogleTrendsStitcher.get_scaling_metadata(a, b)
    assert meta["degenerate"] is True and meta["f"] == 1.0
    ok = GoogleTrendsStitcher.get_scaling_metadata(_win("2026-01-01", "2026-03-31", value=2.0), b)
    assert ok["degenerate"] is False and ok["f"] == pytest.approx(0.4)


def test_degenerate_seam_inside_window_raises_with_dates_and_sums():
    chain = _chain(zero_seam=len(_chain()) - 2)  # last seam: near the final date
    with pytest.raises(DegenerateSeamError) as exc:
        GoogleTrendsStitcher.stitch_multiple_intervals(
            chain, fail_on_degenerate_seam_within_days=85
        )
    assert isinstance(exc.value, ValueError)
    msg = str(exc.value)
    assert "seam ending" in msg and "overlap sums 0 vs" in msg


def test_degenerate_seam_outside_window_is_allowed():
    chain = _chain(zero_seam=0)  # oldest seam, far from the final date
    final = max(s.index.max() for s in chain)
    seam_end = chain[0].index.intersection(chain[1].index)[-1]
    assert (final - seam_end).days > 85
    out = GoogleTrendsStitcher.stitch_multiple_intervals(
        chain, fail_on_degenerate_seam_within_days=85
    )
    pd.testing.assert_series_equal(out, GoogleTrendsStitcher.stitch_multiple_intervals(chain))


def test_window_boundary_is_inclusive_of_n_days():
    chain = _chain(zero_seam=2)
    final = max(s.index.max() for s in chain)
    seam_end = chain[2].index.intersection(chain[3].index)[-1]
    gap = (final - seam_end).days
    with pytest.raises(DegenerateSeamError):
        GoogleTrendsStitcher.stitch_multiple_intervals(chain, fail_on_degenerate_seam_within_days=gap)
    GoogleTrendsStitcher.stitch_multiple_intervals(chain, fail_on_degenerate_seam_within_days=gap - 1)


def test_default_none_unchanged_and_healthy_chain_unaffected():
    degenerate = _chain(zero_seam=len(_chain()) - 2)
    default = GoogleTrendsStitcher.stitch_multiple_intervals(degenerate)
    explicit_none = GoogleTrendsStitcher.stitch_multiple_intervals(
        degenerate, fail_on_degenerate_seam_within_days=None
    )
    pd.testing.assert_series_equal(default, explicit_none)
    healthy = _chain()
    pd.testing.assert_series_equal(
        GoogleTrendsStitcher.stitch_multiple_intervals(healthy),
        GoogleTrendsStitcher.stitch_multiple_intervals(healthy, fail_on_degenerate_seam_within_days=85),
    )
    assert GoogleTrendsStitcher.stitch_multiple_intervals([]).empty


def test_guard_adds_no_lookahead():
    """Mutating data after t never changes the stitched values before the
    last seam, with or without the keyword."""
    base = _chain(seed=3)
    seam_start = base[-2].index.intersection(base[-1].index)[0]
    mutated = [s.copy() for s in base]
    mutated[-1].loc[mutated[-1].index > seam_start + pd.Timedelta(days=40)] *= 3.0
    for kw in ({}, {"fail_on_degenerate_seam_within_days": 85}):
        a = GoogleTrendsStitcher.stitch_multiple_intervals(base, **kw)
        b = GoogleTrendsStitcher.stitch_multiple_intervals(mutated, **kw)
        before = a.index < seam_start
        pd.testing.assert_series_equal(a[before], b[before])


def test_compute_asvi_tail_last_value_bit_identical():
    rng = np.random.default_rng(7)
    for n in (5, 40, 85, 86, 120, 365):
        s = pd.Series(
            rng.random(n) * 80, index=pd.date_range("2025-01-01", periods=n, freq="D")
        )
        s.iloc[::11] = 0.0  # exercises the epsilon clip
        full = ASVICalculator.compute_asvi(s).dropna()
        tail = ASVICalculator.compute_asvi_tail(s).dropna()
        assert full.empty == tail.empty
        if not full.empty:
            assert tail.iloc[-1] == full.iloc[-1]  # bit-identical, no tolerance
            assert tail.index[-1] == full.index[-1]


def test_compute_asvi_tail_nan_in_window_falls_back_to_full():
    s = pd.Series(np.arange(1.0, 201.0), index=pd.date_range("2025-01-01", periods=200, freq="D"))
    s.iloc[-1] = np.nan
    full = ASVICalculator.compute_asvi(s).dropna()
    tail = ASVICalculator.compute_asvi_tail(s).dropna()
    assert tail.iloc[-1] == full.iloc[-1] and tail.index[-1] == full.index[-1]


# ── bulk read ───────────────────────────────────────────────────────────────


TERMS = ["AAL", "ABR", "AGNC", "ARCC", "MSFT", "TSLA", "NVDA", "AMD"]


def _fill(store, terms, *, n=365, at=FRESH, seed=11):
    rng = np.random.default_rng(seed)
    for k, t in enumerate(terms):
        vals = 10.0 + rng.random(n) * 60.0 + k
        start = datetime(2025, 11, 1)
        store.save_stitched_series(
            t,
            [{"date": (start + timedelta(days=i)).date(), "value": float(v)} for i, v in enumerate(vals)],
            at, replace=True,
        )


def test_bulk_matches_per_term_rows_and_handles_missing_and_empty():
    store = TrendsStore()
    _fill(store, TERMS)
    bulk = store.get_stitched_rows_bulk(TERMS + ["NOPE"])
    assert set(bulk) == set(TERMS)
    for t in TERMS:
        assert bulk[t] == store.get_stitched_rows(t)
    assert store.get_stitched_rows_bulk([]) == {}
    assert set(store.get_stitched_rows_bulk()) == set(TERMS)


def test_bulk_chunks_under_the_variable_limit():
    store = TrendsStore()
    _fill(store, ["AAL"], n=10)
    terms = [f"T{i}" for i in range(1300)] + ["AAL"]
    assert set(store.get_stitched_rows_bulk(terms)) == {"AAL"}


def _count_connects(store):
    box = {"n": 0}

    def _on_connect(*_a):
        box["n"] += 1

    event.listen(store.engine, "connect", _on_connect)
    return box


def _old_path_asvi(store, symbols, now):
    """The pre-change per-symbol logic, reproduced for parity."""
    summary = store.stitched_summary()
    stale_after = timedelta(hours=settings.GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS * 2)
    out = {}
    for sym in symbols:
        at = (summary.get(sym) or {}).get("stitched_at")
        if at is None or now - at > stale_after:
            continue
        data = store.get_stitched_series(sym)
        if data:
            s = pd.Series([float(d["value"]) for d in data], index=[d["date"] for d in data])
            valid = ASVICalculator.compute_asvi(s).dropna()
            if not valid.empty:
                out[sym] = float(valid.iloc[-1])
    return out


@pytest.fixture
def trends_on(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 24.0)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_MAX_SECONDS_PER_CYCLE", 600.0)


def _run_step(monkeypatch, store, symbols):
    monkeypatch.setattr("data.trends_store.TrendsStore", lambda *a, **k: store)
    df = pd.DataFrame({"Symbol": symbols})
    _apply_google_trends_asvi(df, now=NOW)
    return dict(zip(df["Symbol"], df["Google_Trends_ASVI"]))


def test_asvi_step_parity_with_old_per_symbol_path(trends_on, monkeypatch):
    store = TrendsStore()
    _fill(store, TERMS)
    # one stale term, one short series (no ASVI), one never stored
    _fill(store, ["OLD"], at=NOW - timedelta(hours=100), seed=2)
    _fill(store, ["SHORT"], n=5, seed=3)
    symbols = TERMS + ["OLD", "SHORT", "UNSTORED"]
    expected = _old_path_asvi(store, symbols, NOW)
    got = _run_step(monkeypatch, store, symbols)
    assert set(expected) == set(TERMS)
    for sym in symbols:
        if sym in expected:
            assert got[sym] == expected[sym]  # bit-identical
        else:
            assert pd.isna(got[sym])


def test_asvi_step_uses_one_bulk_read_not_one_connection_per_symbol(trends_on, monkeypatch):
    results = {}
    for n in (3, 8):
        store = TrendsStore()
        _fill(store, [f"X{i}" for i in range(n)])
        box = _count_connects(store)
        calls = {"series": 0, "bulk": 0}
        orig_series, orig_bulk = store.get_stitched_series, store.get_stitched_rows_bulk
        store.get_stitched_series = lambda *a, **k: (calls.__setitem__("series", calls["series"] + 1), orig_series(*a, **k))[1]
        store.get_stitched_rows_bulk = lambda *a, **k: (calls.__setitem__("bulk", calls["bulk"] + 1), orig_bulk(*a, **k))[1]
        got = _run_step(monkeypatch, store, [f"X{i}" for i in range(n)])
        assert all(not pd.isna(v) for v in got.values())
        assert calls == {"series": 0, "bulk": 1}
        results[n] = box["n"]
        store.engine.dispose()
    assert results[3] == results[8] <= 3  # independent of the symbol count


def test_asvi_step_one_bad_symbol_does_not_abort(trends_on, monkeypatch):
    store = TrendsStore()
    _fill(store, ["AAL", "ABR"])
    real = store.get_stitched_rows_bulk

    def _poisoned(terms):
        out = real(terms)
        out["AAL"] = [{"date": "x", "value": "not-a-number"}]
        return out

    store.get_stitched_rows_bulk = _poisoned
    got = _run_step(monkeypatch, store, ["AAL", "ABR"])
    assert pd.isna(got["AAL"]) and not pd.isna(got["ABR"])


def test_terms_view_parity_and_single_bulk_read(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 24.0)
    store = TrendsStore()
    _fill(store, TERMS)
    box = _count_connects(store)
    calls = {"rows": 0, "bulk": 0}
    orig_rows, orig_bulk = store.get_stitched_rows, store.get_stitched_rows_bulk
    store.get_stitched_rows = lambda *a, **k: (calls.__setitem__("rows", calls["rows"] + 1), orig_rows(*a, **k))[1]
    store.get_stitched_rows_bulk = lambda *a, **k: (calls.__setitem__("bulk", calls["bulk"] + 1), orig_bulk(*a, **k))[1]

    out = build_terms_view(store, TERMS, now=NOW)
    assert calls == {"rows": 0, "bulk": 1}
    assert box["n"] <= 5  # latest_batches + summary + bulk, not one per term
    for row in out["terms"]:
        s = ASVICalculator.compute_asvi(
            pd.Series(
                [float(r["value"]) for r in orig_rows(row["term"])],
                index=[r["date"] for r in orig_rows(row["term"])],
            )
        ).dropna()
        assert row["latest_asvi"] == float(s.iloc[-1])
        assert row["latest_asvi_date"] == s.index[-1].isoformat()[:10]
