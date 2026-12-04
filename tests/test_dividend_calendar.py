"""``data/dividend_calendar.py``: the once-per-ET-day FMP ``/dividends-calendar`` fetch behind the
paper-lab dividend gate. Offline: ``fmp_client.dividends_calendar`` is a counting fake; the root
conftest redirects ``LOCAL_DATA_ROOT`` per test and restores ``_STATE``
(``tests/_process_global_caches.py``). Row shape = the one measured on 2026-12-03.
"""
from __future__ import annotations

import threading
import time
from datetime import date

import pytest

from data import dividend_calendar as dc
from data import fmp_client

TODAY = date(2026, 12, 3)


def _row(sym, d="2026-12-02", amount=0.25, **extra):
    row = {"symbol": sym, "date": d, "recordDate": d, "paymentDate": "2026-12-20",
           "declarationDate": "2026-11-10", "adjDividend": amount, "dividend": amount,
           "yield": 1.1, "frequency": "Quarterly"}
    row.update(extra)
    return row


@pytest.fixture
def fake(monkeypatch):
    state = {"calls": [], "payload": [], "delay": 0.0}

    def _fn(from_date, to_date):
        state["calls"].append((from_date, to_date))
        if state["delay"]:
            time.sleep(state["delay"])
        if isinstance(state["payload"], Exception):
            raise state["payload"]
        return state["payload"]

    monkeypatch.setattr(fmp_client, "dividends_calendar", _fn)
    return state


def test_window_is_eight_days_and_longer_than_the_staleness_bound():
    assert dc._WINDOW_DAYS == 8 and dc.window_start(TODAY) == date(2026, 11, 25)
    assert dc._WINDOW_DAYS >= dc._STALE_DAYS + 1


def test_row_cap_is_above_the_measured_load_for_the_window():
    # ~165 rows/day measured on 2026-12-03 -> ~1,320 for 8 days; the cap leaves headroom above 2,000.
    assert 2000 < dc._ROW_CAP_SUSPECT < 4000


def test_parse_keeps_only_symbol_and_date_and_a_zero_amount_is_still_a_listing():
    rows = dc.parse_rows([_row("DIV"), _row("SDIV", amount=0), _row("SRET", amount=None, dividend=None),
                          _row("OTC", "2026-12-03", adjDividend=None)])
    assert rows == [{"symbol": "DIV", "date": "2026-12-02"}, {"symbol": "SDIV", "date": "2026-12-02"},
                    {"symbol": "SRET", "date": "2026-12-02"}, {"symbol": "OTC", "date": "2026-12-03"}]


def test_parse_unreadable_date_is_kept_as_none_and_symbolless_rows_warn_once(caplog):
    bad = _row("AAA")
    bad["date"] = "soon"
    with caplog.at_level("WARNING"):
        rows = dc.parse_rows([bad, {"date": "2026-12-02", "dividend": 1.0}, _row("")])
    assert rows == [{"symbol": "AAA", "date": None}]
    assert len([r for r in caplog.records if "without a symbol" in r.getMessage()]) == 1


def test_a_renamed_date_field_fails_closed_into_a_trigger():
    row = _row("AAA")
    row["exDate"] = row.pop("date")
    assert dc.parse_rows([row]) == [{"symbol": "AAA", "date": None}]


def test_fetches_the_window_once_per_et_day(fake):
    fake["payload"] = [_row("DIV")]
    start, rows = dc.day_rows(TODAY)
    assert start == date(2026, 11, 25) and rows == [{"symbol": "DIV", "date": "2026-12-02"}]
    assert dc.day_rows(TODAY) is not None and dc.day_rows(TODAY, allow_fetch=False) is not None
    assert fake["calls"] == [("2026-11-25", "2026-12-03")]
    dc.day_rows(date(2026, 12, 4))                                  # the next ET day: a new request
    assert fake["calls"][-1] == ("2026-11-26", "2026-12-04") and len(fake["calls"]) == 2


def test_disk_copy_survives_a_restart_the_same_day_and_is_refetched_the_next(fake):
    fake["payload"] = [_row("DIV"), _row("BAD", d="nope")]
    dc.day_rows(TODAY)
    assert dc._disk_path().is_file()
    dc.reset_cache()                                                # a restart: memory gone, disk stays
    # reset_cache clears memory only; the file is the same day's
    start, rows = dc.day_rows(TODAY)
    assert rows == [{"symbol": "DIV", "date": "2026-12-02"}, {"symbol": "BAD", "date": None}]
    assert len(fake["calls"]) == 1
    dc.reset_cache()
    dc.day_rows(date(2026, 12, 4))
    assert len(fake["calls"]) == 2


def test_disk_path_follows_the_redirected_fundamentals_directory(monkeypatch, tmp_path):
    monkeypatch.setattr("data.market_data._fund_disk_dir", lambda: str(tmp_path / "cache" / "fundamentals"))
    assert dc._disk_path() == tmp_path / "cache" / "fmp_dividends_calendar.json"


def test_failure_is_remembered_for_fifteen_minutes(fake, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(dc, "_monotonic", lambda: clock["t"])
    fake["payload"] = RuntimeError("fmp down")
    assert dc.day_rows(TODAY) is None and dc.day_rows(TODAY) is None
    assert len(fake["calls"]) == 1
    clock["t"] += dc._RETRY_SECONDS + 1
    fake["payload"] = [_row("DIV")]
    assert dc.day_rows(TODAY) is not None and len(fake["calls"]) == 2


@pytest.mark.parametrize("payload", [{"Error Message": "x"}, "nope", None])
def test_non_list_answer_is_unknown_and_not_stored(fake, payload):
    fake["payload"] = payload
    assert dc.day_rows(TODAY) is None
    assert not dc._disk_path().exists()


def test_row_cap_gives_unknown_and_just_under_is_trusted(fake):
    fake["payload"] = [_row(f"S{i}") for i in range(dc._ROW_CAP_SUSPECT)]
    assert dc.day_rows(TODAY) is None and not dc._disk_path().exists()
    dc.reset_cache()
    fake["payload"] = [_row(f"S{i}") for i in range(dc._ROW_CAP_SUSPECT - 1)]
    assert dc.day_rows(TODAY) is not None


def test_out_of_plan_endpoint_is_never_called(fake, monkeypatch):
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda path: path == "dividends-calendar")
    assert dc.day_rows(TODAY) is None and fake["calls"] == []


def test_no_fetch_never_calls_the_vendor_and_does_not_wait_on_a_held_lock(fake):
    assert dc.day_rows(TODAY, allow_fetch=False) is None and fake["calls"] == []
    dc._LOCK.acquire()
    try:
        out = {}
        t = threading.Thread(target=lambda: out.update(v=dc.day_rows(TODAY, allow_fetch=False)))
        t.start()
        t.join(2.0)
        assert not t.is_alive() and out["v"] is None
    finally:
        dc._LOCK.release()


def test_concurrent_callers_share_one_request(fake):
    fake["payload"] = [_row("DIV")]
    fake["delay"] = 0.2
    results = []
    ts = [threading.Thread(target=lambda: results.append(dc.day_rows(TODAY))) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(fake["calls"]) == 1 and all(r is not None for r in results)


def test_reset_cache_forgets_memory_and_the_failure_memo(fake):
    fake["payload"] = RuntimeError("down")
    dc.day_rows(TODAY)
    dc.reset_cache()
    fake["payload"] = [_row("DIV")]
    assert dc.day_rows(TODAY) is not None


def test_dividends_calendar_client_path_and_params(monkeypatch):
    seen = {}
    monkeypatch.setattr(fmp_client, "_fmp_get", lambda path, params=None, **kw: seen.update(p=path, q=params) or [])
    assert fmp_client.dividends_calendar("2026-11-25", "2026-12-03") == []
    assert seen == {"p": "dividends-calendar", "q": {"from": "2026-11-25", "to": "2026-12-03"}}
