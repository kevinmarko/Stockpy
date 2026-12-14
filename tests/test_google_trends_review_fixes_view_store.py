"""Review fixes 2026-12-14 (findings 3, 9, 12): the viewer's staleness floor,
the index-friendly batch-window read and the prune that keeps splice history."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import text

from data import trends_view
from data.trends_stitcher import GoogleTrendsStitcher
from data.trends_store import (
    BATCH_COMPLETE,
    BATCH_KIND_INCREMENTAL,
    TrendsStore,
    batch_window_id,
    new_batch_id,
)
from data.trends_view import STALE_FLOOR_HOURS, build_svi_view, stale_after_hours
from settings import settings

from tests.test_trends_view import _series_windows

NOW = datetime(2026, 10, 11, 12, 0, 0)


# ── finding 3: staleness floor ───────────────────────────────────────────────


@pytest.mark.parametrize("interval", [0.0, -5.0, float("nan"), float("inf"), float("-inf")])
def test_invalid_interval_falls_back_to_floor(monkeypatch, interval):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", interval)
    hours = stale_after_hours()
    assert hours == STALE_FLOOR_HOURS == 48.0
    assert math.isfinite(hours) and timedelta(hours=hours) > timedelta(0)


@pytest.mark.parametrize("interval,expected", [(1.0, 48.0), (24.0, 48.0), (168.0, 336.0), (30.0, 60.0)])
def test_normal_interval(monkeypatch, interval, expected):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", interval)
    assert stale_after_hours() == expected


def test_zero_interval_does_not_mark_fresh_batch_stale(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 0.0)
    age, stale = trends_view._age_and_stale(NOW - timedelta(hours=1), NOW)
    assert age == 1.0 and stale is False


# ── helpers ──────────────────────────────────────────────────────────────────


def _store(tmp_path):
    return TrendsStore(f"sqlite:///{tmp_path / 't.db'}")


def _add_batch(store, term, batch_id, started, windows=None, reason=None):
    windows = windows if windows is not None else _series_windows()
    store.record_batch(
        batch_id=batch_id, query_term=term, started_at=started,
        finished_at=started + timedelta(minutes=1), windows_expected=len(windows),
        windows=[
            (batch_window_id(batch_id, s.index[0].date(), s.index[-1].date()),
             [{"date": d.date(), "value": float(v)} for d, v in s.items()])
            for s in windows
        ],
        status=BATCH_COMPLETE, reason=reason,
    )
    return windows


def _inc_batch(store, term, started, window_start):
    inc_id = new_batch_id(BATCH_KIND_INCREMENTAL)
    win = pd.Series([50.0, 51.0], index=pd.date_range(window_start, periods=2))
    meta = {"incremental": {"f": 1.0, "overlap_days": 1,
                            "window_start": window_start.date().isoformat(),
                            "window_end": (window_start + timedelta(days=1)).date().isoformat()}}
    _add_batch(store, term, inc_id, started, [win], reason=json.dumps(meta))
    return inc_id


# ── finding 9: index-friendly read ───────────────────────────────────────────


def test_load_batch_windows_uses_index_not_scan(tmp_path):
    store = _store(tmp_path)
    _add_batch(store, "AAL", "bA", NOW)
    _add_batch(store, "AAL", "bB", NOW + timedelta(days=1))
    from data.trends_store import _batch_window_range
    from data.trends_store import RawTrendsDownload

    with store.engine.connect() as conn:
        plan = conn.execute(text(
            "EXPLAIN QUERY PLAN SELECT * FROM raw_trends_downloads "
            "WHERE window_id >= :a AND window_id < :b ORDER BY window_id, date"
        ), {"a": "bA/", "b": "bA0"}).fetchall()
    detail = " ".join(str(r[-1]) for r in plan)
    assert "SEARCH" in detail and "ix_raw_trends_downloads_window_id" in detail, detail
    assert "SCAN raw_trends_downloads" not in detail.replace("USING", "")
    # the helper builds exactly that range
    lo, hi = _batch_window_range("bA")
    assert str(lo.right.value) == "bA/" and str(hi.right.value) == "bA0"
    assert RawTrendsDownload.window_id is not None


def test_load_batch_windows_returns_only_that_batch(tmp_path):
    store = _store(tmp_path)
    a = _add_batch(store, "AAL", "bA", NOW)
    _add_batch(store, "AAL", "bAB", NOW + timedelta(days=1))  # shares the "bA" prefix
    _add_batch(store, "AAL", "BA", NOW + timedelta(days=2))   # case-variant id
    rows = store.load_batch_windows("bA")
    assert {r.window_id.split("/")[0] for r in rows} == {"bA"}
    assert len(rows) == sum(len(s) for s in a)


# ── finding 12: prune keeps the splice history ───────────────────────────────


def test_prune_keeps_every_incremental_newer_than_newest_full(tmp_path):
    store = _store(tmp_path)
    full1 = new_batch_id()
    _add_batch(store, "AAL", full1, NOW)
    old_incs = [_inc_batch(store, "AAL", NOW + timedelta(hours=i + 1), NOW) for i in range(3)]
    full2 = new_batch_id()
    _add_batch(store, "AAL", full2, NOW + timedelta(days=1))
    new_incs = [
        _inc_batch(store, "AAL", NOW + timedelta(days=2, hours=i), NOW + timedelta(days=i))
        for i in range(6)
    ]
    store.prune_raw_batches("AAL", keep=2)

    since = store.complete_incremental_batches_since("AAL", None)
    ids = {b["batch_id"] for b in since}
    assert set(new_incs) <= ids                      # all six survive (keep=2)
    assert not (set(old_incs[:1]) & ids)             # older than full2: pruned by keep
    # their raw rows survive too
    for bid in new_incs:
        assert store.load_batch_windows(bid)


def test_prune_without_full_still_bounds_incrementals(tmp_path):
    store = _store(tmp_path)
    ids = [_inc_batch(store, "AAL", NOW + timedelta(hours=i), NOW) for i in range(5)]
    store.prune_raw_batches("AAL", keep=2)
    left = {b["batch_id"] for b in store.complete_incremental_batches_since("AAL", None)}
    assert left == set(ids[-2:])


def test_viewer_recompute_matches_after_many_splices_with_small_keep(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    store = _store(tmp_path)
    series = _series_windows()
    full_start = NOW
    _add_batch(store, "AAL", new_batch_id(), full_start, series)
    stitched = GoogleTrendsStitcher.stitch_multiple_intervals(series).dropna()
    first_splice = stitched.index[-30]
    n = 6
    for i in range(n):
        _inc_batch(store, "AAL", full_start + timedelta(hours=i + 1), first_splice + timedelta(days=i))
    # stored series = the full stitch, but spliced (changed) from the first splice onward
    rows = [
        {"date": d.date(), "value": float(v) + (7.0 if d >= first_splice else 0.0)}
        for d, v in stitched.items()
    ]
    store.save_stitched_series("AAL", rows, NOW + timedelta(days=1), replace=True)

    store.prune_raw_batches("AAL", keep=2)
    out = build_svi_view(store, "AAL", now=NOW + timedelta(days=2))

    assert out["status"] == "ok"
    assert out["incremental"]["splices_since_full"] == n
    assert out["incremental"]["earliest_window_start"] == first_splice.date().isoformat()
    assert out["recompute_check"]["scope"] == "before_first_splice"
    assert out["recompute_check"]["matches"] is True
