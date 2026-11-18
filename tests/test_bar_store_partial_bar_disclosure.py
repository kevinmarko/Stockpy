"""
tests/test_bar_store_partial_bar_disclosure.py -- a mid-session bar served
after the close is DISCLOSED (``df.attrs[PARTIAL_BAR_ATTR]``), never blocked.

An intraday cycle stores today's bar before the 16:30 ET final cutoff. If the
later refresh fails after the close (or the store is readonly and never
refreshes), the DB serves that snapshot as the day's bar. It is real but not
final, and it is NOT stale (no session is missing -- the pipeline's
all-bars-stale synthetic gate must not fire on it).

Fully offline: the deterministic vendor, temp SQLite DB and pinned clock seam
of ``tests/test_historical_store_integrity_fixes.py``.
"""

from __future__ import annotations

import logging

import pandas as pd

import data.historical_store as hs
from data.historical_store import PARTIAL_BAR_ATTR, STALE_BARS_ATTR, HistoricalStore
from pipeline import synthetic_gate
from pipeline.production_steps import _PARTIAL_BAR_ATTR, _collect_partial_bars
from tests.test_historical_store_integrity_fixes import (
    _WIDE,
    _new_store,
    _pin,
    _seed,
    _Vendor,
)
from tests.test_pipeline_stale_bars_and_macro_report import (
    _bars,
    _fetch_returning,
    _Harness,
)

DAY = "2026-11-18"  # Wednesday


def _intraday_seeded(tmp_path, monkeypatch, symbol="PART", day=DAY):
    """A store whose last bar (*day*) was stored at 11:00 ET (in progress)."""
    db, store = _new_store(tmp_path)
    vendor = _Vendor(end=day)
    _seed(store, vendor, monkeypatch, symbol, day, 11, 0)
    return db, store, vendor


class TestPartialBarMarker:
    def test_failed_after_close_refresh_is_partial_but_not_stale(self, tmp_path, monkeypatch, caplog):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 17, 30)
        with caplog.at_level(logging.WARNING, logger="data.historical_store"):
            out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2  # the refresh was attempted and failed
        assert out.attrs[PARTIAL_BAR_ATTR] == DAY
        assert STALE_BARS_ATTR not in out.attrs
        assert any("PARTIAL" in r.getMessage() and "PART" in r.getMessage() for r in caplog.records)

    def test_empty_after_close_refresh_is_partial(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        vendor.empty_when = lambda n: True
        _pin(monkeypatch, DAY, 17, 30)
        out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert out.attrs[PARTIAL_BAR_ATTR] == DAY
        assert STALE_BARS_ATTR not in out.attrs

    def test_readonly_after_close_with_intraday_bar_is_partial(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        _pin(monkeypatch, DAY, 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        out = reader.get_bars("PART", lookback_days=_WIDE, provider=None)
        assert out.attrs[PARTIAL_BAR_ATTR] == DAY
        assert STALE_BARS_ATTR not in out.attrs

    def test_readonly_with_failing_provider_after_close_is_partial(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 17, 30)
        reader = HistoricalStore(db_path=db, readonly=True)
        out = reader.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert out.attrs[PARTIAL_BAR_ATTR] == DAY

    def test_intraday_failed_refresh_is_not_marked(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 14, 0)  # before the cutoff: in-progress is expected
        out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert PARTIAL_BAR_ATTR not in out.attrs
        assert STALE_BARS_ATTR not in out.attrs

    def test_cutoff_boundary(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 16, 29)
        assert PARTIAL_BAR_ATTR not in store.get_bars("PART", lookback_days=_WIDE, provider=vendor).attrs
        _pin(monkeypatch, DAY, 16, 30)
        assert store.get_bars("PART", lookback_days=_WIDE, provider=vendor).attrs[PARTIAL_BAR_ATTR] == DAY

    def test_successful_after_close_refresh_is_not_marked(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        _pin(monkeypatch, DAY, 17, 30)
        out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert len(vendor.calls) == 2
        assert PARTIAL_BAR_ATTR not in out.attrs
        assert STALE_BARS_ATTR not in out.attrs
        # Served from the now-final stored row on the next call, still unmarked.
        again = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert PARTIAL_BAR_ATTR not in again.attrs

    def test_bar_stored_after_close_is_not_marked(self, tmp_path, monkeypatch):
        db, store = _new_store(tmp_path)
        vendor = _Vendor(end=DAY)
        _seed(store, vendor, monkeypatch, "FINL", DAY, 17, 30)
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 19, 0)
        out = store.get_bars("FINL", lookback_days=_WIDE, provider=vendor)
        assert PARTIAL_BAR_ATTR not in out.attrs

    def test_next_morning_pre_open_with_failed_fetch_is_partial_not_stale(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch, day="2026-11-17")
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 8, 0)
        out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert out.index[-1] == pd.Timestamp("2026-11-17")
        assert out.attrs[PARTIAL_BAR_ATTR] == "2026-11-17"
        # Only today's in-progress session is missing: not stale, as before.
        assert STALE_BARS_ATTR not in out.attrs

    def test_next_day_after_close_can_carry_both_markers(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch, day="2026-11-17")
        vendor.fail_when = lambda n: True
        _pin(monkeypatch, DAY, 17, 30)  # Wed's bar is now completed and missing
        out = store.get_bars("PART", lookback_days=_WIDE, provider=vendor)
        assert out.attrs[STALE_BARS_ATTR] == "2026-11-17"
        assert out.attrs[PARTIAL_BAR_ATTR] == "2026-11-17"

    def test_readonly_live_frame_is_not_marked_from_db_state(self, tmp_path, monkeypatch):
        # A session has elapsed, so a readonly store live-fetches (it serves
        # the DB only when nothing elapsed); that frame is not DB state.
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch, day="2026-11-17")
        _pin(monkeypatch, DAY, 17, 30)
        vendor.end = pd.Timestamp(DAY)
        reader = HistoricalStore(db_path=db, readonly=True)
        out = reader.get_bars("PART", lookback_days=_WIDE, provider=vendor)  # live fetch succeeds
        assert out.index[-1] == pd.Timestamp(DAY)
        assert PARTIAL_BAR_ATTR not in out.attrs

    def test_helper_never_raises(self, tmp_path, monkeypatch):
        db, store, vendor = _intraday_seeded(tmp_path, monkeypatch)
        _pin(monkeypatch, DAY, 17, 30)
        df = store._read_from_db("PART", _WIDE)

        def _boom():
            raise RuntimeError("db gone")

        monkeypatch.setattr(store, "_get_conn", _boom)
        out = store._mark_if_partial(df, "PART", hs._now_et())
        assert PARTIAL_BAR_ATTR not in out.attrs
        assert store._mark_if_partial(pd.DataFrame(), "PART", hs._now_et()).empty


class TestPipelineDisclosure:
    def test_attr_literal_matches_store_constant(self):
        assert _PARTIAL_BAR_ATTR == PARTIAL_BAR_ATTR == "partial_last_bar_date"
        assert _PARTIAL_BAR_ATTR != STALE_BARS_ATTR

    def test_collect_partial_bars(self):
        a = _bars()
        a.attrs[_PARTIAL_BAR_ATTR] = "2026-11-17"
        assert _collect_partial_bars({"A": a, "B": _bars(), "C": "x"}) == {"A": "2026-11-17"}
        assert _collect_partial_bars(None) == {}
        assert _collect_partial_bars(["x"]) == {}

    def test_funnel_records_partial_bars_without_stale_or_synthetic(self, monkeypatch):
        a, b = _bars(), _bars()
        a.attrs[_PARTIAL_BAR_ATTR] = "2026-11-17"
        h = _Harness(monkeypatch, _fetch_returning({"AAA": a, "BBB": b}))
        ctx = h.run()
        summary = ctx.context_extras["data_fetch_partial_bars"]
        assert summary == {"count": 1, "symbols": ["AAA"], "oldest_last_bar": "2026-11-17"}
        assert ctx.context_extras["universe_funnel"]["partial_last_bars"] == summary
        assert "data_fetch_stale_bars" not in ctx.context_extras
        assert "stale_bars" not in ctx.context_extras["universe_funnel"]
        assert any(w.startswith("Partial last bars") for w in h.warnings())
        assert synthetic_gate.is_cycle_synthetic(ctx) is False

    def test_all_symbols_partial_is_not_synthetic(self, monkeypatch):
        tech = {}
        for s in ("AAA", "BBB"):
            df = _bars()
            df.attrs[_PARTIAL_BAR_ATTR] = "2026-11-17"
            tech[s] = df
        h = _Harness(monkeypatch, _fetch_returning(tech))
        ctx = h.run()
        assert ctx.context_extras["data_fetch_partial_bars"]["count"] == 2
        assert synthetic_gate.is_cycle_synthetic(ctx) is False
        # Not synthetic (the cycle runs and writes), but the freshness marker is
        # not stamped, so the next interval cycle re-pulls the final bars.
        assert h.refreshed == []

    def test_no_partial_bars_no_entry(self, monkeypatch):
        h = _Harness(monkeypatch, _fetch_returning({"AAA": _bars(), "BBB": _bars()}))
        ctx = h.run()
        assert "data_fetch_partial_bars" not in ctx.context_extras
        assert "partial_last_bars" not in ctx.context_extras["universe_funnel"]
        assert h.refreshed == [True]  # control: a clean real cycle still stamps
