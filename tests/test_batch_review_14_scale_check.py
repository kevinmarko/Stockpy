"""Batch review 14, br005: the one-time deep scale check must not re-run on
every top-up while the symbol's primary bars vendor is frozen.

Live (2026-12-01): ET's FMP bars frozen at 2026-11-11; every cycle's top-up
was a substituted frame, which is served and never stored, so no scale-check
row was ever recorded and the 583-bar deep fetch repeated ~2x per cycle.
Doc: ``docs/known_issues/batch_review_14_fixes_2026_12.md``.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import data.historical_store as hs
from tests.test_historical_store_stale_primary_substitution import (  # noqa: F401
    NOW_DAY,
    SYM,
    _FakeVendor,
    _fresh_substitution_reports,
    _get,
    _scale_check_rows,
    seeded,
)

SHORT_WINDOW = 100  # a top-up window; the deep check asks for the whole stored span


def _forget_scale_check(db: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM price_bars_scale_check WHERE symbol = ?", (SYM,))
        conn.commit()


def test_frozen_primary_defers_the_deep_check_for_the_et_day(seeded, monkeypatch):
    db, store, fmp = seeded
    _forget_scale_check(db)  # a history that was never deep-checked
    assert _scale_check_rows(db) == 0

    fmp.calls.clear()
    _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97), hour=10)
    first = list(fmp.calls)
    assert first and max(first) > SHORT_WINDOW, "the first top-up runs the deep check"

    fmp.calls.clear()
    _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97), hour=11)
    _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97), hour=13)
    later = list(fmp.calls)
    assert later, "the top-ups still happen"
    assert max(later) <= SHORT_WINDOW, f"deep check re-ran while frozen: {later}"
    # CONSTRAINT #4: nothing was compared against real primary data, so no
    # check is recorded as passed.
    assert _scale_check_rows(db) == 0


def test_deep_check_is_retried_the_next_et_day(seeded, monkeypatch):
    db, store, fmp = seeded
    _forget_scale_check(db)
    _get(store, monkeypatch, fmp, _FakeVendor(NOW_DAY, scale=0.97), hour=10)
    fmp.calls.clear()
    _get(store, monkeypatch, fmp, _FakeVendor("2026-11-20", scale=0.97), day="2026-11-20", hour=10)
    assert fmp.calls and max(fmp.calls) > SHORT_WINDOW


def test_unfrozen_primary_still_records_the_check(seeded, monkeypatch):
    """FMP current again: the deep check runs, compares real primary data and
    records it, as before."""
    db, store, fmp = seeded
    _forget_scale_check(db)
    fresh = _FakeVendor(NOW_DAY, scale=1.0)
    _get(store, monkeypatch, fresh, _FakeVendor(NOW_DAY, scale=0.97), hour=17)
    assert _scale_check_rows(db) == 1
