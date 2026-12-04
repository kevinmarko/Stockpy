"""A failed FMP analyst fetch must not shadow the last real consensus.

Bug sweep pipeline/ (T4 slot 5), finding F1
(``docs/known_issues/fmp_analyst_failure_sentinel_shadows_consensus_2026_11.md``):
``fetch_analyst_snapshot`` returns ``{}`` for every failure (outage, 429,
rejected key) as well as for "no coverage". ``_apply_fmp_analyst`` used to
write an all-NULL ``fmp-no-data`` row dated today on ``{}``; the store serves
the newest row, so that sentinel replaced a covered symbol's real consensus
with NaN and the cadence gate then skipped the retry for a day.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from pipeline.production_steps import _apply_fmp_analyst
from settings import settings


class _FakeAnalystStore:
    """In-memory stand-in for ``HistoricalStore``'s analyst_history methods,
    with the same newest-row (``ORDER BY as_of DESC``) and
    ``INSERT OR REPLACE`` on ``(symbol, as_of)`` semantics."""

    rows: dict = {}

    def __init__(self, *a, **kw):
        pass

    def analyst_latest_status(self, symbols):
        out = {}
        for sym in symbols:
            latest = self.latest_analyst_as_of(sym)
            if latest:
                out[sym] = {"as_of": latest, "fetched_at": None, "source": None}
        return out

    def latest_analyst_as_of(self, symbol):
        dates = [d for (s, d) in self.rows if s == symbol.upper()]
        return max(dates) if dates else None

    def upsert_analyst_snapshot(self, symbol, as_of, **fields):
        self.rows[(symbol.upper(), as_of)] = {
            "symbol": symbol.upper(), "as_of": as_of,
            "target_consensus": fields.get("target_consensus"),
            "grade_score": fields.get("grade_score"),
            "source": fields.get("source"),
        }
        return 1

    def get_analyst_snapshot(self, symbol, *, as_of=None):
        latest = self.latest_analyst_as_of(symbol)
        return dict(self.rows[(symbol.upper(), latest)]) if latest else {}


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(settings, "FMP_ANALYST_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_ANALYST_REFRESH_HOURS", 24)
    _FakeAnalystStore.rows = {}
    with patch("data.historical_store.HistoricalStore", _FakeAnalystStore):
        yield _FakeAnalystStore


def _run(fetch_result):
    df = pd.DataFrame({"Symbol": ["AAPL"], "Price": [100.0]})
    with patch("data.fmp_feeds_company.fetch_analyst_snapshot", return_value=fetch_result) as fetch:
        _apply_fmp_analyst(df)
    return df, fetch


def _yesterday() -> str:
    return (date.today() - timedelta(days=2)).isoformat()


def test_failed_fetch_keeps_the_last_real_consensus(store):
    store.rows[("AAPL", _yesterday())] = {
        "symbol": "AAPL", "as_of": _yesterday(), "target_consensus": 120.0,
        "grade_score": 0.7, "source": "fmp",
    }
    df, fetch = _run({})  # FMP outage: indistinguishable from "no coverage"
    assert fetch.call_count == 1
    # No sentinel shadows the real row ...
    assert all(r["source"] != "fmp-no-data" for r in store.rows.values())
    # ... so the archived consensus still reaches the dashboard.
    assert df.loc[0, "Analyst_Target_Consensus"] == pytest.approx(120.0)
    assert df.loc[0, "Analyst_Target_Upside"] == pytest.approx(0.2)


def test_symbol_never_covered_still_gets_the_sentinel(store):
    _run({})
    assert [r["source"] for r in store.rows.values()] == ["fmp-no-data"]
    # The sentinel makes the next cycle skip the fetch (no endless re-fetch).
    _, fetch = _run({})
    assert fetch.call_count == 0


def test_stale_sentinel_is_renewed_on_another_empty_fetch(store):
    store.rows[("AAPL", _yesterday())] = {
        "symbol": "AAPL", "as_of": _yesterday(), "target_consensus": None,
        "grade_score": None, "source": "fmp-no-data",
    }
    _run({})
    assert store().latest_analyst_as_of("AAPL") == datetime.now(timezone.utc).date().isoformat()


def test_successful_fetch_is_archived(store):
    df, _ = _run({"target_consensus": 110.0, "grade_score": 0.5, "source": "fmp"})
    assert df.loc[0, "Analyst_Target_Consensus"] == pytest.approx(110.0)
