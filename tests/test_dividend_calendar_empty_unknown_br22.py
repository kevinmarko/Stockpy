"""br-22 C1: an empty / unattributable dividends-calendar answer is UNKNOWN, never a known empty window."""
from __future__ import annotations

import json
from datetime import date

import pytest

from data import dividend_calendar as dc
from data import fmp_client

TODAY = date(2026, 12, 3)


@pytest.fixture
def fake(monkeypatch):
    state = {"calls": 0, "payload": []}

    def _fn(from_date, to_date):
        state["calls"] += 1
        return state["payload"]

    monkeypatch.setattr(fmp_client, "dividends_calendar", _fn)
    return state


@pytest.mark.parametrize("payload", [[], [{"Error Message": "x"}], [{"sym": "AAA", "date": "2026-12-02"}]])
def test_parse_rows_empty_or_unattributable_is_unknown(payload):
    assert dc.parse_rows(payload) is None


@pytest.mark.parametrize("payload", [[], [{"Error Message": "x"}]])
def test_day_rows_unknown_and_nothing_persisted(fake, payload):
    fake["payload"] = payload
    assert dc.day_rows(TODAY) is None
    assert dc._STATE.get("mem") is None
    assert not dc._disk_path().exists()


def test_stored_empty_rows_on_disk_are_not_trusted(fake):
    start = dc.window_start(TODAY)
    path = dc._disk_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"et_date": TODAY.isoformat(), "from": start.isoformat(), "rows": []}))
    assert dc._read_disk(TODAY, start) is None
    fake["payload"] = [{"symbol": "AAA", "date": "2026-12-02"}]
    got = dc.day_rows(TODAY)
    assert got is not None and got[1] == [{"symbol": "AAA", "date": "2026-12-02"}]
    assert fake["calls"] == 1
