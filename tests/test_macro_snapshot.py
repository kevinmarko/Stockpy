"""
tests/test_macro_snapshot.py
=============================
Offline tests for ``execution/macro_snapshot.py`` -- the zero-network,
DB-cache-only ``MacroEconomicDTO`` loader used as the fallback for
``execution/compose.py::compose_and_emit`` and
``execution/flatten_proposal.py::emit_flatten_proposal`` when no explicit
macro DTO is passed in.

The cache is seeded ONLY with what production writes: a real
``DataEngine.fetch_macro_history()`` (its ``fred`` client swapped for a fake,
no network) feeding the real ``HistoricalStore.get_macro()`` ->
``_upsert_macro`` writer. SAHMREALTIME is in the cache only when the fake
FRED serves it (``_fred_series_map(sahm=...)``); otherwise the writer's
optional-series handling leaves it out, exactly as a failed FRED fetch would.
(An earlier version of this file seeded SAHMREALTIME by hand while the writer
never stored it, which hid that the reader returned ``None`` on every
production call -- PR #1186 review.)

Proves:
  * Contract: every series the reader reads is one the writer stores.
  * Publisher first (F2): a fresh cached SAHMREALTIME is the Sahm value, with
    the REAL FRED shape (UNRATE's unpublished 2025-10) measured, not
    data_unavailable; without it the gapped UNRATE honestly gives
    data_unavailable. A stale SAHMREALTIME falls back to UNRATE.
  * UNRATE fallback: Sahm equal to ``macro_engine.sahm_from_unrate`` on the
    cached UNRATE, ``data_unavailable=False``, dated ``macro_data_as_of``.
  * Stale, missing, gapped or too-short series -> a DTO with
    ``data_unavailable=True`` and NaN for each unusable value (kill switch on),
    which the risk gate handles without crashing.
  * No cache (no DB file, no table, no rows) -> ``None`` with a WARNING; a
    read error (F5) -> the all-NaN ``data_unavailable`` DTO, never ``None``.
  * Rows dated after ``now`` do not change the result (as-of read).

The seeding helpers (``_fred_series_map``, ``_history_frame``, ``_seeded``,
``NOW``) are reused by ``tests/test_flatten_proposal.py``.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import data_engine
import settings as settings_mod
from data.historical_store import HistoricalStore
from data_engine import (
    FRED_MACRO_HISTORY_OPTIONAL_SERIES,
    FRED_MACRO_HISTORY_SERIES,
    DataEngine,
)
from execution.broker_base import OrderIntent, OrderSide, OrderType
import execution.macro_snapshot as macro_snapshot
from execution.macro_snapshot import CACHE_SERIES, REQUIRED_CACHE_SERIES, load_cached_macro_dto
from execution.risk_gate import PreTradeRiskGate, RiskContext
from macro_engine import sahm_from_unrate

#: Pinned read time: every seeded date below is relative to it.
NOW = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
#: Newest daily observation (one business day behind NOW, as FRED posts).
LAST_DAILY = "2026-11-17"
#: Newest monthly UNRATE observation (October's, published early November).
LAST_MONTH = "2026-10-01"

#: 24 months of UNRATE ending LAST_MONTH: flat, then rising (Sahm 0.7).
UNRATE_VALUES = [3.9] * 18 + [4.0, 4.1, 4.3, 4.5, 4.6, 4.7]

#: REAL FRED data (public CSVs, fetched 2026-11-18). UNRATE 2023-01-01 ..
#: 2026-10-01 as published: October 2025 was never published (blank in the
#: CSV, NaN here), so every 15-month window through 2026-12 holds a gap.
REAL_UNRATE = [
    3.5, 3.6, 3.5, 3.4, 3.6, 3.6, 3.5, 3.7, 3.7, 3.9, 3.7, 3.8,          # 2023
    3.7, 3.9, 3.9, 3.9, 3.9, 4.1, 4.2, 4.2, 4.1, 4.1, 4.2, 4.1,          # 2024
    4.0, 4.2, 4.2, 4.2, 4.3, 4.1, 4.3, 4.3, 4.4, float("nan"), 4.5, 4.4,  # 2025
    4.3, 4.4, 4.3, 4.3, 4.3, 4.2, 4.1, 4.1, 4.2, 4.1,                    # 2026-01..10
]
#: FRED SAHMREALTIME 2025-01-01 .. 2026-10-01 as published (2025-10 blank,
#: but published around it).
REAL_SAHMREALTIME = [
    0.27, 0.23, 0.2, 0.17, 0.1, 0.1, 0.1, 0.13, 0.23, float("nan"), 0.43, 0.35,  # 2025
    0.3, 0.27, 0.2, 0.13, 0.1, 0.07, -0.03, -0.07, 0.0, 0.0,                    # 2026-01..10
]


class _FakeFred:
    """``fredapi.Fred`` stand-in: full-history ``get_series`` per series id."""

    def __init__(self, series_map: dict):
        self._series_map = series_map

    def get_series(self, series_id: str, **kwargs) -> pd.Series:
        return self._series_map[series_id].sort_index()


def _daily(values, end=LAST_DAILY) -> pd.Series:
    return pd.Series(list(values), index=pd.bdate_range(end=end, periods=len(values)), dtype=float)


def _monthly(values, end=LAST_MONTH) -> pd.Series:
    return pd.Series(list(values), index=pd.date_range(end=end, periods=len(values), freq="MS"),
                     dtype=float)


def _fred_series_map(*, vix=(15.0, 16.0, 17.0, 18.0, 19.0), t10y2y=(0.5, 0.5, 0.4, 0.4, 0.3),
                     oas=(3.0, 3.1, 3.2, 3.1, 3.0), unrate=None, daily_end=LAST_DAILY,
                     unrate_end=LAST_MONTH, sahm=None, sahm_end=None) -> dict:
    """Every series ``fetch_macro_history()`` asks FRED for. ``sahm=None``
    leaves SAHMREALTIME out: the fake FRED then fails that fetch, and the
    writer leaves the optional column out of the cache."""
    series_map = {
        "VIXCLS": _daily(vix, daily_end),
        "T10Y2Y": _daily(t10y2y, daily_end),
        "BAMLH0A0HYM2": _daily(oas, daily_end),
        "BAA10Y": _daily([2.0] * 5, daily_end),
        "UNRATE": _monthly(UNRATE_VALUES if unrate is None else unrate, unrate_end),
        "T10YIE": _daily([2.3] * 5, daily_end),
        "BAMLC0A0CM": _daily([1.0] * 5, daily_end),
        "FEDFUNDS": _monthly([4.0] * 5, unrate_end),
    }
    if sahm is not None:
        series_map["SAHMREALTIME"] = _monthly(sahm, sahm_end or unrate_end)
    assert set(FRED_MACRO_HISTORY_SERIES) - set(series_map) <= FRED_MACRO_HISTORY_OPTIONAL_SERIES
    assert set(series_map) <= set(FRED_MACRO_HISTORY_SERIES)
    return series_map


def _real_series_map(**overrides) -> dict:
    """The real FRED shape as of NOW: UNRATE with its 2025-10 gap and the
    published SAHMREALTIME."""
    kwargs = dict(unrate=REAL_UNRATE, sahm=REAL_SAHMREALTIME)
    kwargs.update(overrides)
    return _fred_series_map(**kwargs)


def _history_frame(monkeypatch, series_map: dict) -> pd.DataFrame:
    """The frame the REAL ``DataEngine.fetch_macro_history()`` returns for
    ``series_map`` (no network: its fredapi client is the fake)."""
    monkeypatch.setattr(data_engine, "Fred", lambda api_key: _FakeFred(series_map))
    frame = DataEngine(fred_api_key="fake-test-key").fetch_macro_history()
    assert not frame.empty
    return frame


def _seed_cache(db_path: str, frame: pd.DataFrame) -> None:
    """Write ``frame`` through the production writer path:
    ``HistoricalStore.get_macro()``'s top-up -> ``_upsert_macro``."""
    de = MagicMock()
    de.fetch_macro_history.return_value = frame
    HistoricalStore(db_path=db_path).get_macro("VIXCLS", data_engine=de)


def _point_database_url_at(monkeypatch, db_path: str) -> None:
    """Repoint ``load_cached_macro_dto``'s internal
    ``HistoricalStore(readonly=True)`` at *db_path*."""
    monkeypatch.setattr(
        settings_mod.settings, "DATABASE_URL", f"sqlite:///{db_path}", raising=False,
    )


def _seeded(tmp_path, monkeypatch, frame: pd.DataFrame) -> str:
    db_path = str(tmp_path / "macro.db")
    _seed_cache(db_path, frame)
    _point_database_url_at(monkeypatch, db_path)
    return db_path


def _cached_series_ids(db_path: str) -> set:
    store = HistoricalStore(db_path=db_path, readonly=True)
    with store._lock:
        rows = store._get_conn().execute(
            "SELECT DISTINCT series_id FROM macro_history WHERE value IS NOT NULL"
        ).fetchall()
    return {r[0] for r in rows}


def _buy() -> OrderIntent:
    return OrderIntent(strategy_id="test", symbol="AAPL", side=OrderSide.BUY, qty=1.0,
                       order_type=OrderType.MARKET)


# ---------------------------------------------------------------------------
# Reader/writer contract
# ---------------------------------------------------------------------------

class TestReaderWriterContract:
    def test_cache_series_are_a_subset_of_what_the_writer_stores(self):
        assert set(CACHE_SERIES) <= set(FRED_MACRO_HISTORY_SERIES)
        assert REQUIRED_CACHE_SERIES == CACHE_SERIES
        # The bug this pins: the reader once needed SAHMREALTIME while the
        # writer never stored it. Now the writer stores it and it is read.
        assert "SAHMREALTIME" in FRED_MACRO_HISTORY_SERIES
        assert macro_snapshot.SAHM_SOURCE_SERIES == ("SAHMREALTIME", "UNRATE")

    def test_writer_frame_has_exactly_the_declared_series(self, monkeypatch):
        frame = _history_frame(monkeypatch, _real_series_map())
        assert list(frame.columns) == list(FRED_MACRO_HISTORY_SERIES)

    def test_seeded_cache_holds_every_cache_series(self, tmp_path, monkeypatch):
        db_path = _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))
        assert set(CACHE_SERIES) <= _cached_series_ids(db_path)

    def test_failed_sahmrealtime_fetch_leaves_it_out_of_the_cache(self, tmp_path, monkeypatch):
        db_path = _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))
        cached = _cached_series_ids(db_path)
        assert "SAHMREALTIME" not in cached
        assert set(CACHE_SERIES) - {"SAHMREALTIME"} <= cached


# ---------------------------------------------------------------------------
# load_cached_macro_dto
# ---------------------------------------------------------------------------

class TestLoadCachedMacroDto:
    def test_returns_none_when_db_file_absent(self, tmp_path, monkeypatch, caplog):
        _point_database_url_at(monkeypatch, str(tmp_path / "empty.db"))

        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            result = load_cached_macro_dto(now=NOW)

        assert result is None
        assert any("no cached macro data available" in r.message for r in caplog.records)

    def test_builds_real_dto_with_sahm_derived_from_cached_unrate(self, tmp_path, monkeypatch):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None
        assert dto.data_unavailable is False
        assert dto.sahm_used_fallback is False
        assert dto.vix == 19.0
        assert dto.yield_curve == 0.3
        assert dto.credit_spread == 3.0
        expected_sahm = sahm_from_unrate(_monthly(UNRATE_VALUES))
        assert math.isfinite(expected_sahm)
        assert dto.sahm_rule_indicator == expected_sahm
        assert dto.sahm_rule_indicator == pytest.approx(0.7, abs=1e-9)
        assert dto.macro_data_as_of == {
            "VIXCLS": LAST_DAILY, "T10Y2Y": LAST_DAILY,
            "BAMLH0A0HYM2": LAST_DAILY, "SAHMREALTIME": None, "UNRATE": LAST_MONTH,
        }
        # Sahm 0.7 >= 0.5 on real inputs: the kill switch fires on a
        # measurement, not on missing data.
        assert dto.killSwitch is True
        # Never fabricated: the cache holds neither CPI YoY nor DGS10.
        assert math.isnan(dto.inflation) and math.isnan(dto.nominal_10y)
        assert dto.hmm_risk_on_probability is None

    def test_calm_cached_data_reads_as_calm(self, tmp_path, monkeypatch):
        calm = _fred_series_map(unrate=[4.0] * 24)
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, calm))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is False
        assert dto.sahm_rule_indicator == 0.0
        assert dto.killSwitch is False
        assert dto.market_regime == "RISK ON"

    def test_default_now_uses_data_engine_clock(self, tmp_path, monkeypatch):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))
        monkeypatch.setattr(data_engine, "_utc_now", lambda: NOW)

        dto = load_cached_macro_dto()

        assert dto is not None and dto.data_unavailable is False

    def test_stale_cache_gives_data_unavailable(self, tmp_path, monkeypatch, caplog):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))
        # Two months later: the daily series (10-day bound) are stale; UNRATE
        # (100-day bound) is 75 days old and still current.
        later = datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)

        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            dto = load_cached_macro_dto(now=later)

        assert dto is not None
        assert dto.data_unavailable is True
        assert dto.killSwitch is True
        assert dto.market_regime == "RECESSION"
        assert math.isnan(dto.vix) and math.isnan(dto.yield_curve) and math.isnan(dto.credit_spread)
        assert math.isfinite(dto.sahm_rule_indicator)
        assert dto.macro_data_as_of == {
            "VIXCLS": None, "T10Y2Y": None, "BAMLH0A0HYM2": None,
            "SAHMREALTIME": None, "UNRATE": LAST_MONTH,
        }
        assert any("stale" in r.message and "data_unavailable=True" in r.message
                   for r in caplog.records)

    def test_stale_unrate_alone_gives_data_unavailable(self, tmp_path, monkeypatch):
        # Daily series current; UNRATE's newest month is 170 days old.
        series_map = _fred_series_map(unrate_end="2026-06-01")
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is True
        assert math.isnan(dto.sahm_rule_indicator)
        assert dto.sahm_used_fallback is True
        assert dto.vix == 19.0  # the current series keep their real readings
        assert dto.macro_data_as_of["UNRATE"] is None

    def test_missing_series_gives_data_unavailable(self, tmp_path, monkeypatch):
        # A cache whose writer never stored the HY OAS (e.g. an older frame).
        frame = _history_frame(monkeypatch, _fred_series_map()).drop(columns=["BAMLH0A0HYM2"])
        _seeded(tmp_path, monkeypatch, frame)

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None
        assert dto.data_unavailable is True
        assert dto.killSwitch is True
        assert math.isnan(dto.credit_spread)
        assert dto.vix == 19.0 and dto.yield_curve == 0.3
        assert dto.macro_data_as_of["BAMLH0A0HYM2"] is None

    def test_unpublished_unrate_month_in_window_is_not_skipped(self, tmp_path, monkeypatch):
        """A month FRED never published ('.', stored as NULL and dropped by
        the cache read) must be a gap in the Sahm window, as on the live
        path -- not a silently stretched window."""
        values = list(UNRATE_VALUES)
        values[-6] = float("nan")  # inside the last 15 months
        series_map = _fred_series_map(unrate=values)
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is True
        assert math.isnan(dto.sahm_rule_indicator)

    def test_unpublished_month_outside_window_is_harmless(self, tmp_path, monkeypatch):
        values = list(UNRATE_VALUES)
        values[2] = float("nan")  # 21 months back: outside the 15-month window
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map(unrate=values)))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is False
        assert dto.sahm_rule_indicator == sahm_from_unrate(_monthly(values))

    def test_insufficient_unrate_history_gives_data_unavailable(self, tmp_path, monkeypatch):
        series_map = _fred_series_map(unrate=UNRATE_VALUES[-14:])  # 14 < 15 months
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is True
        assert math.isnan(dto.sahm_rule_indicator)

    def test_rows_after_now_do_not_change_the_result(self, tmp_path, monkeypatch):
        """As-of read: observations dated after ``now`` are invisible, so
        mutating them leaves the DTO bit-identical."""
        as_of = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)  # Friday

        def _dto_for(late_vix):
            series_map = _fred_series_map(vix=(15.0, 16.0, 17.0, 18.0, late_vix))
            db_dir = tmp_path / f"vix_{late_vix}"
            db_dir.mkdir()
            _seeded(db_dir, monkeypatch, _history_frame(monkeypatch, series_map))
            return load_cached_macro_dto(now=as_of)

        a, b = _dto_for(19.0), _dto_for(99.0)
        assert a.vix == b.vix == 17.0  # the 2026-11-13 row, not the 11-17 one
        assert (a.yield_curve, a.credit_spread, a.sahm_rule_indicator, a.macro_data_as_of) == (
            b.yield_curve, b.credit_spread, b.sahm_rule_indicator, b.macro_data_as_of)
        assert a.macro_data_as_of["VIXCLS"] == "2026-11-13"


    def test_unexpected_failure_after_cache_read_fails_closed(self, tmp_path, monkeypatch, caplog):
        """A bug past the point where the cache was seen must not turn a
        present cache back into a silent ``None`` (fail open)."""
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))

        def _boom(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(data_engine, "fred_observation_is_stale", _boom)
        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            dto = load_cached_macro_dto(now=NOW)

        assert dto is not None and dto.data_unavailable is True
        assert math.isnan(dto.vix) and math.isnan(dto.sahm_rule_indicator)
        assert dto.killSwitch is True
        assert any("fail closed" in r.message for r in caplog.records)

# ---------------------------------------------------------------------------
# F2: the publisher's Sahm first, on the REAL FRED shape
# ---------------------------------------------------------------------------

class TestPublishedSahmFirst:
    def test_real_fred_shape_is_measured_with_the_published_sahm(self, tmp_path, monkeypatch):
        """NOW = 2026-11-18: UNRATE's unpublished 2025-10 sits in every
        15-month window, so a UNRATE-derived Sahm is NaN, but FRED publishes
        SAHMREALTIME around it. The DTO is measured and carries that value."""
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))
        assert math.isnan(sahm_from_unrate(_monthly(REAL_UNRATE)))  # the derived path can't

        dto = load_cached_macro_dto(now=NOW)

        assert dto is not None
        assert dto.data_unavailable is False
        assert dto.sahm_used_fallback is False
        assert dto.sahm_rule_indicator == REAL_SAHMREALTIME[-1] == 0.0
        assert dto.macro_data_as_of == {
            "VIXCLS": LAST_DAILY, "T10Y2Y": LAST_DAILY, "BAMLH0A0HYM2": LAST_DAILY,
            "SAHMREALTIME": "2026-10-01", "UNRATE": None,
        }
        assert dto.killSwitch is False
        assert dto.market_regime == "RISK ON"

    def test_as_of_an_earlier_month_reads_that_months_published_value(
        self, tmp_path, monkeypatch,
    ):
        """Same real cache read as of 2026-08-20: the newest visible
        SAHMREALTIME is 2026-08's published -0.07 (a real negative reading,
        not a placeholder). The as-of filter is by observation date, like
        every other series here."""
        daily = [15.0 + 0.01 * i for i in range(70)]  # ~14 weeks of business days
        series_map = _real_series_map(vix=daily, t10y2y=[0.4] * 70, oas=[3.0] * 70)
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=datetime(2026, 8, 20, 15, 0, tzinfo=timezone.utc))

        assert dto is not None and dto.data_unavailable is False
        assert dto.sahm_rule_indicator == -0.07
        assert dto.macro_data_as_of["SAHMREALTIME"] == "2026-08-01"

    def test_real_gapped_unrate_without_sahmrealtime_is_data_unavailable(
        self, tmp_path, monkeypatch, caplog,
    ):
        """The honest outcome when the publisher's value is not cached: the
        gapped UNRATE cannot give a Sahm reading, so the DTO fails closed."""
        _seeded(tmp_path, monkeypatch,
                _history_frame(monkeypatch, _fred_series_map(unrate=REAL_UNRATE)))

        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            dto = load_cached_macro_dto(now=NOW)

        assert dto is not None
        assert dto.data_unavailable is True
        assert dto.sahm_used_fallback is True
        assert math.isnan(dto.sahm_rule_indicator)
        assert dto.killSwitch is True
        assert dto.vix == 19.0  # the direct series keep their real readings
        assert dto.macro_data_as_of["SAHMREALTIME"] is None
        assert dto.macro_data_as_of["UNRATE"] is None
        assert any("no cached SAHMREALTIME" in r.message and "not computable" in r.message
                   for r in caplog.records)

    def test_published_value_is_preferred_over_the_derived_one(self, tmp_path, monkeypatch):
        # Gapless UNRATE (derived Sahm 0.7) and a fresh published 0.63.
        series_map = _fred_series_map(sahm=[0.4, 0.5, 0.63])
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=NOW)

        assert dto.data_unavailable is False
        assert dto.sahm_rule_indicator == 0.63
        assert dto.macro_data_as_of["SAHMREALTIME"] == LAST_MONTH
        assert dto.macro_data_as_of["UNRATE"] is None

    def test_stale_sahmrealtime_falls_back_to_unrate(self, tmp_path, monkeypatch, caplog):
        # Published series stopped at 2026-06 (170 days before NOW).
        series_map = _fred_series_map(sahm=[0.1, 0.2, 9.9], sahm_end="2026-06-01")
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        with caplog.at_level(logging.INFO, logger="execution.macro_snapshot"):
            dto = load_cached_macro_dto(now=NOW)

        assert dto.data_unavailable is False
        assert dto.sahm_rule_indicator == sahm_from_unrate(_monthly(UNRATE_VALUES)) == 0.7
        assert dto.macro_data_as_of["SAHMREALTIME"] is None
        assert dto.macro_data_as_of["UNRATE"] == LAST_MONTH
        assert any("from cached UNRATE" in r.message and "SAHMREALTIME stale" in r.message
                   for r in caplog.records)

    def test_stale_sahmrealtime_and_stale_unrate_is_data_unavailable(self, tmp_path, monkeypatch):
        series_map = _fred_series_map(unrate_end="2026-06-01", sahm=[0.1, 0.2, 0.3])
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, series_map))

        dto = load_cached_macro_dto(now=NOW)

        assert dto.data_unavailable is True
        assert math.isnan(dto.sahm_rule_indicator)


# ---------------------------------------------------------------------------
# F5: a read error is not an empty cache
# ---------------------------------------------------------------------------

def _assert_all_unavailable(dto) -> None:
    assert dto is not None
    assert dto.data_unavailable is True
    assert dto.killSwitch is True
    for value in (dto.vix, dto.yield_curve, dto.credit_spread, dto.sahm_rule_indicator):
        assert math.isnan(value)
    assert dto.macro_data_as_of == {sid: None for sid in CACHE_SERIES}


class TestReadErrorsFailClosed:
    def test_a_series_read_that_raises_fails_closed(self, tmp_path, monkeypatch, caplog):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))
        real_read = HistoricalStore._read_macro_series

        def _flaky(self, series_id):
            if series_id == "T10Y2Y":
                raise sqlite3.OperationalError("database disk image is malformed")
            return real_read(self, series_id)

        monkeypatch.setattr(HistoricalStore, "_read_macro_series", _flaky)
        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            dto = load_cached_macro_dto(now=NOW)

        _assert_all_unavailable(dto)
        assert any("could not be read" in r.message and "fail closed" in r.message
                   for r in caplog.records)

    def test_unparseable_rows_fail_closed(self, tmp_path, monkeypatch):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))
        monkeypatch.setattr(HistoricalStore, "_read_macro_series",
                            lambda self, sid: pd.DataFrame({"when": ["x"], "v": [1.0]}))

        _assert_all_unavailable(load_cached_macro_dto(now=NOW))

    def test_store_that_cannot_be_opened_while_its_file_exists_fails_closed(
        self, tmp_path, monkeypatch,
    ):
        import data.historical_store as historical_store

        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))

        class _Unopenable:
            def __init__(self, *args, **kwargs):
                raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(historical_store, "HistoricalStore", _Unopenable)

        _assert_all_unavailable(load_cached_macro_dto(now=NOW))

    def test_table_check_that_raises_fails_closed(self, tmp_path, monkeypatch):
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _real_series_map()))

        def _boom(store):
            raise sqlite3.DatabaseError("file is not a database")

        monkeypatch.setattr(macro_snapshot, "_macro_table_exists", _boom)

        _assert_all_unavailable(load_cached_macro_dto(now=NOW))

    def test_a_db_file_that_is_not_a_database_fails_closed(self, tmp_path, monkeypatch):
        db_path = tmp_path / "garbage.db"
        db_path.write_bytes(b"this is not an SQLite database, just bytes" * 50)
        _point_database_url_at(monkeypatch, str(db_path))

        _assert_all_unavailable(load_cached_macro_dto(now=NOW))

    def test_absent_db_file_is_no_cache_and_never_opens_the_store(
        self, tmp_path, monkeypatch,
    ):
        import data.historical_store as historical_store

        _point_database_url_at(monkeypatch, str(tmp_path / "never_created.db"))
        opened = []

        class _Recorder:
            def __init__(self, *args, **kwargs):
                opened.append((args, kwargs))
                raise AssertionError("must not open a store for an absent DB file")

        monkeypatch.setattr(historical_store, "HistoricalStore", _Recorder)

        assert load_cached_macro_dto(now=NOW) is None
        assert opened == []
        assert not (tmp_path / "never_created.db").exists()  # read-only: nothing created

    def test_db_without_the_macro_table_is_no_cache(self, tmp_path, monkeypatch, caplog):
        db_path = tmp_path / "other.db"
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("CREATE TABLE something_else (x INTEGER)")
        _point_database_url_at(monkeypatch, str(db_path))

        with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
            assert load_cached_macro_dto(now=NOW) is None
        assert any("no macro_history table" in r.message for r in caplog.records)

    def test_table_with_zero_rows_is_no_cache(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "fresh.db")
        HistoricalStore(db_path=db_path)  # the writer creates the schema, no rows
        _point_database_url_at(monkeypatch, db_path)

        assert load_cached_macro_dto(now=NOW) is None


# ---------------------------------------------------------------------------
# Downstream: the risk gate on a data_unavailable DTO
# ---------------------------------------------------------------------------

class TestRiskGateOnUnavailableDto:
    def test_macro_checks_fail_closed_without_crashing_on_nan_fields(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr(settings_mod.settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
        _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))
        dto = load_cached_macro_dto(now=datetime(2027, 3, 1, tzinfo=timezone.utc))
        assert dto is not None and dto.data_unavailable is True
        assert np.isnan(dto.vix)

        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=dto, is_premium_sell_strategy=True)
        kill = gate.macro_kill_switch_check(_buy(), ctx)
        stress = gate.stress_scenario_check(_buy(), ctx)
        hmm = gate.hmm_regime_check(_buy(), ctx)

        assert kill.passed is False and "macro data unavailable" in kill.reason
        assert stress.passed is False and "macro data unavailable" in stress.reason
        assert hmm.passed is True  # no HMM in a cache read: skipped, as documented
