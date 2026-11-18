"""macro_snapshot's SAHMREALTIME read must be fed by the PRODUCTION macro-cache
writer (``DataEngine.fetch_macro_history`` -> ``HistoricalStore._upsert_macro``).

``tests/test_macro_snapshot.py`` seeds the cache with a hand-built DataFrame that
already contains SAHMREALTIME, which hid that the real writer never fetched it,
so ``load_cached_macro_dto`` always returned ``None`` (macro gate checks skipped).
Here the cache is filled by the real ``fetch_macro_history`` against a fake FRED
client. No network.
"""

from __future__ import annotations

import logging

import pandas as pd

import settings as settings_mod
from data.historical_store import HistoricalStore
from execution.macro_snapshot import load_cached_macro_dto

_SERIES = ["VIXCLS", "T10Y2Y", "BAMLH0A0HYM2", "BAA10Y", "UNRATE", "T10YIE",
           "BAMLC0A0CM", "FEDFUNDS", "SAHMREALTIME"]


class _FakeFred:
    def __init__(self, series_ids):
        self.requested = []
        self._ids = set(series_ids)

    def get_series(self, series_id, **kwargs):
        self.requested.append(series_id)
        if series_id not in self._ids:
            raise ValueError("Bad Request.  The series does not exist.")
        idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=5)
        base = {"SAHMREALTIME": [0.1, 0.1, 0.2, 0.3, 0.57], "VIXCLS": [15, 16, 17, 18, 22.0]}
        vals = base.get(series_id, [1.0, 1.1, 1.2, 1.3, 1.4])
        return pd.Series(vals, index=idx, dtype=float)


def _engine(fred):
    from data_engine import DataEngine
    de = DataEngine.__new__(DataEngine)
    de.fred = fred
    return de


def _point_db(monkeypatch, db_path):
    monkeypatch.setattr(settings_mod.settings, "DATABASE_URL",
                        f"sqlite:///{db_path}", raising=False)


def test_real_writer_populates_sahm_and_snapshot_returns_it(tmp_path, monkeypatch):
    db = str(tmp_path / "m.db")
    _point_db(monkeypatch, db)
    fred = _FakeFred(_SERIES)
    HistoricalStore(db_path=db).get_macro("VIXCLS", data_engine=_engine(fred))

    assert "SAHMREALTIME" in fred.requested
    dto = load_cached_macro_dto()
    assert dto is not None
    assert dto.sahm_rule_indicator == 0.57  # the cached value, not a default
    assert dto.vix == 22.0


def test_sahm_unavailable_degrades_to_none_not_zero(tmp_path, monkeypatch, caplog):
    """FRED lacking SAHMREALTIME must not abort the other series, and the
    snapshot must stay honest (None), never a 0.0 'no recession' reading."""
    db = str(tmp_path / "m2.db")
    _point_db(monkeypatch, db)
    fred = _FakeFred([s for s in _SERIES if s != "SAHMREALTIME"])
    HistoricalStore(db_path=db).get_macro("VIXCLS", data_engine=_engine(fred))
    # other series still cached
    assert not HistoricalStore(db_path=db)._read_macro_series("VIXCLS").empty

    with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
        assert load_cached_macro_dto() is None
    assert any("SAHMREALTIME" in r.message for r in caplog.records)


def test_empty_db_is_none(tmp_path, monkeypatch):
    _point_db(monkeypatch, str(tmp_path / "e.db"))
    assert load_cached_macro_dto() is None


# --- as-of staleness guard -------------------------------------------------
from datetime import datetime, timedelta, timezone  # noqa: E402

_NOW = datetime(2026, 11, 18, tzinfo=timezone.utc)


def _seed(db, daily_end, sahm_date):
    """Seed via the store's write path with explicit observation dates."""
    d_idx = pd.bdate_range(end=pd.Timestamp(daily_end), periods=3)
    df = pd.DataFrame(
        {"VIXCLS": 20.0, "T10Y2Y": 0.4, "BAMLH0A0HYM2": 3.5}, index=d_idx
    )
    df.loc[pd.Timestamp(sahm_date), "SAHMREALTIME"] = 0.3
    df = df.sort_index()
    de = type("DE", (), {"fetch_macro_history": lambda self: df})()
    HistoricalStore(db_path=db).get_macro("VIXCLS", data_engine=de)


def test_fresh_returns_dto(tmp_path, monkeypatch):
    db = str(tmp_path / "f.db")
    _point_db(monkeypatch, db)
    _seed(db, "2026-11-17", "2026-11-01")
    assert load_cached_macro_dto(now=_NOW) is not None


def test_stale_daily_series_returns_none_with_warning(tmp_path, monkeypatch, caplog):
    db = str(tmp_path / "d.db")
    _point_db(monkeypatch, db)
    _seed(db, "2026-11-05", "2026-11-01")  # daily series 13 days old
    with caplog.at_level(logging.WARNING, logger="execution.macro_snapshot"):
        assert load_cached_macro_dto(now=_NOW) is None
    msg = " ".join(r.message for r in caplog.records)
    assert "stale" in msg and "VIXCLS" in msg and "2026-11-05" in msg


def test_sahm_age_boundary(tmp_path, monkeypatch):
    db = str(tmp_path / "s.db")
    _point_db(monkeypatch, db)
    _seed(db, "2026-11-17", (_NOW - timedelta(days=69)).strftime("%Y-%m-%d"))
    assert load_cached_macro_dto(now=_NOW) is not None
    db2 = str(tmp_path / "s2.db")
    _point_db(monkeypatch, db2)
    _seed(db2, "2026-11-17", (_NOW - timedelta(days=71)).strftime("%Y-%m-%d"))
    assert load_cached_macro_dto(now=_NOW) is None


def test_now_is_honored(tmp_path, monkeypatch):
    db = str(tmp_path / "n.db")
    _point_db(monkeypatch, db)
    _seed(db, "2026-11-17", "2026-11-01")
    assert load_cached_macro_dto(now=_NOW) is not None
    assert load_cached_macro_dto(now=_NOW + timedelta(days=30)) is None
