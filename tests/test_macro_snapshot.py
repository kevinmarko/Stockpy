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
``_upsert_macro`` writer. There are deliberately no SAHMREALTIME rows: the
production writer never stores that series, and an earlier version of this
file seeded it by hand, which hid that the reader required it and so
returned ``None`` on every production call (PR #1186 review).

Proves:
  * Contract: every series the reader requires is one the writer stores.
  * Happy path: a real DTO, Sahm equal to ``macro_engine.sahm_from_unrate``
    on the cached UNRATE, ``data_unavailable=False``, dated ``macro_data_as_of``.
  * Stale, missing, gapped or too-short series -> a DTO with
    ``data_unavailable=True`` and NaN for each unusable value (kill switch on),
    which the risk gate handles without crashing.
  * Empty cache -> ``None`` with a WARNING.
  * Rows dated after ``now`` do not change the result (as-of read).
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import data_engine
import settings as settings_mod
from data.historical_store import HistoricalStore
from data_engine import FRED_MACRO_HISTORY_SERIES, DataEngine
from execution.broker_base import OrderIntent, OrderSide, OrderType
from execution.macro_snapshot import REQUIRED_CACHE_SERIES, load_cached_macro_dto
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
                     unrate_end=LAST_MONTH) -> dict:
    """Every series ``fetch_macro_history()`` asks FRED for."""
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
    assert set(series_map) == set(FRED_MACRO_HISTORY_SERIES)
    return series_map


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
    def test_required_series_are_a_subset_of_what_the_writer_stores(self):
        assert set(REQUIRED_CACHE_SERIES) <= set(FRED_MACRO_HISTORY_SERIES)
        # The bug this pins: SAHMREALTIME is never written to the cache.
        assert "SAHMREALTIME" not in FRED_MACRO_HISTORY_SERIES
        assert "SAHMREALTIME" not in REQUIRED_CACHE_SERIES

    def test_writer_frame_has_exactly_the_declared_series(self, monkeypatch):
        frame = _history_frame(monkeypatch, _fred_series_map())
        assert list(frame.columns) == list(FRED_MACRO_HISTORY_SERIES)

    def test_seeded_cache_holds_every_required_series_and_no_sahmrealtime(
        self, tmp_path, monkeypatch,
    ):
        db_path = _seeded(tmp_path, monkeypatch, _history_frame(monkeypatch, _fred_series_map()))
        cached = _cached_series_ids(db_path)
        assert set(REQUIRED_CACHE_SERIES) <= cached
        assert "SAHMREALTIME" not in cached


# ---------------------------------------------------------------------------
# load_cached_macro_dto
# ---------------------------------------------------------------------------

class TestLoadCachedMacroDto:
    def test_returns_none_when_db_empty(self, tmp_path, monkeypatch, caplog):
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
            "BAMLH0A0HYM2": LAST_DAILY, "UNRATE": LAST_MONTH,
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
            "VIXCLS": None, "T10Y2Y": None, "BAMLH0A0HYM2": None, "UNRATE": LAST_MONTH,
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
