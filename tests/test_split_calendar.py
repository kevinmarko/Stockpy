"""``data/split_calendar.py``: the once-per-ET-day FMP ``/splits-calendar`` fetch behind the
fundamentals price-basis guard (batch review 17 br009). Offline: ``fmp_client.splits_calendar``
is a counting fake; the root conftest redirects ``LOCAL_DATA_ROOT`` per test and restores
``_STATE`` (``tests/_process_global_caches.py``).
"""
from __future__ import annotations

import threading
import time
from datetime import date

import pytest

from data import fmp_client
from data import split_calendar as sc
from settings import settings

TODAY = date(2026, 12, 3)


def _row(sym, d, num, den, kind="stock-split"):
    return {"symbol": sym, "date": d, "numerator": num, "denominator": den, "splitType": kind}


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

    monkeypatch.setattr(fmp_client, "splits_calendar", _fn)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 259_200)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 4)
    return state


def test_window_follows_the_longer_of_the_ttl_and_the_fallback_age(fake, monkeypatch):
    assert sc.window_days() == 7                                   # max(3, 4) + 3
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 10 * 86_400 + 1)
    assert sc.window_days() == 14                                  # ceil(10.0..) = 11, + 3
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
    monkeypatch.setattr(settings, "FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS", 0)
    assert sc.window_days() == 4
    assert sc.window_start(TODAY) == date(2026, 11, 29)


def test_fetches_the_window_once_and_answers_each_symbol(fake):
    fake["payload"] = [_row("CBSH", "2026-12-01", 21, 20, "stock-dividend"),
                       _row("ZZZ", "2026-11-30", 1, 200), _row("AAA", "2026-12-02", 1, 1)]
    assert sc.splits_between("CBSH", date(2026, 11, 30), TODAY, allow_fetch=True) == [date(2026, 12, 1)]
    assert sc.splits_between("cbsh", date(2026, 12, 2), TODAY, allow_fetch=True) == []   # before start
    assert sc.splits_between("ZZZ", date(2026, 11, 29), TODAY, allow_fetch=True) == [date(2026, 11, 30)]
    assert sc.splits_between("AAA", date(2026, 11, 29), TODAY, allow_fetch=True) == []   # ratio 1 is no split
    assert sc.splits_between("NONE", date(2026, 11, 29), TODAY, allow_fetch=True) == []
    assert fake["calls"] == [("2026-11-26", "2026-12-03")]


def test_start_before_the_window_is_unknown(fake):
    assert sc.splits_between("AAA", date(2026, 11, 25), TODAY, allow_fetch=True) is None
    assert fake["calls"] == []


def test_a_new_day_fetches_again(fake):
    sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True)
    sc.splits_between("AAA", date(2026, 12, 2), date(2026, 12, 4), allow_fetch=True)
    assert len(fake["calls"]) == 2


def test_disk_copy_is_reused_after_a_restart_and_without_fetch_permission(fake):
    fake["payload"] = [_row("AAA", "2026-12-02", 5, 4)]
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    assert sc._disk_path().is_file()
    sc.reset_cache()                                               # a fresh process
    fake["payload"] = RuntimeError("must not be called")
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=False) == [date(2026, 12, 2)]
    sc.reset_cache()
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    assert len(fake["calls"]) == 1


def test_no_fetch_permission_and_nothing_stored_is_unknown(fake):
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=False) is None
    assert fake["calls"] == []


def test_concurrent_callers_share_one_request(fake):
    fake["delay"] = 0.05
    fake["payload"] = [_row("AAA", "2026-12-02", 5, 4)]
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True))) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [[date(2026, 12, 2)]] * 8
    assert len(fake["calls"]) == 1


def test_failure_is_remembered_for_the_retry_window_then_retried(fake, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(sc, "_monotonic", lambda: clock["t"])
    fake["payload"] = fmp_client.FMPUnavailable("down")
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) is None
    clock["t"] += 899
    assert sc.splits_between("BBB", date(2026, 12, 1), TODAY, allow_fetch=True) is None
    assert len(fake["calls"]) == 1
    clock["t"] += 2                                                # 901 s after the failure
    fake["payload"] = [_row("AAA", "2026-12-02", 5, 4)]
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    assert len(fake["calls"]) == 2


def test_out_of_plan_endpoint_is_unknown_without_a_request(fake, monkeypatch):
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan", lambda path: path == "splits-calendar")
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) is None
    assert fake["calls"] == []


def test_malformed_rows_are_dropped_individually(fake):
    fake["payload"] = [
        _row("GOOD", "2026-12-02", 2, 1), _row("BADDATE", "not-a-date", 2, 1),
        _row("NONUM", "2026-12-02", None, 1), _row("NEG", "2026-12-02", -2, 1),
        _row("ZERO", "2026-12-02", 2, 0), "junk", {"date": "2026-12-02", "numerator": 2, "denominator": 1},
    ]
    assert sc.splits_between("GOOD", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    for sym in ("BADDATE", "NONUM", "NEG", "ZERO"):
        assert sc.splits_between(sym, date(2026, 12, 1), TODAY, allow_fetch=True) == []


@pytest.mark.parametrize("payload", [{"error": "x"}, "oops", None,
                                     [_row("AAA", "2026-12-02", 2, 1)] * sc._ROW_CAP_SUSPECT])
def test_non_list_or_possibly_truncated_answer_is_unknown(fake, payload):
    fake["payload"] = payload
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) is None
    assert not sc._disk_path().exists()                            # never stored


def test_just_under_the_row_cap_is_trusted(fake):
    fake["payload"] = [_row(f"S{i}", "2026-12-02", 2, 1) for i in range(sc._ROW_CAP_SUSPECT - 1)]
    assert sc.splits_between("S5", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]


def test_splits_calendar_client_path_and_params(monkeypatch):
    seen = {}
    monkeypatch.setattr(fmp_client, "_fmp_get", lambda path, params=None, **kw: seen.update(p=path, q=params) or [])
    assert fmp_client.splits_calendar("2026-11-26", "2026-12-03") == []
    assert seen == {"p": "splits-calendar", "q": {"from": "2026-11-26", "to": "2026-12-03"}}


def test_day_rows_known_unknown_and_no_fetch(fake):
    """``day_rows`` is the lab split gate's view: the same single fetch as ``splits_between``."""
    assert sc.day_rows(TODAY, allow_fetch=False) is None          # nothing held, no fetch allowed
    assert fake["calls"] == []
    fake["payload"] = [_row("CBSH", "2026-12-01", 21, 20, "stock-dividend")]
    start, rows = sc.day_rows(TODAY)
    assert start == sc.window_start(TODAY)
    assert rows == [{"symbol": "CBSH", "date": "2026-12-01", "ratio": pytest.approx(1.05)}]
    assert sc.splits_between("CBSH", date(2026, 11, 30), TODAY, allow_fetch=True) == [date(2026, 12, 1)]
    assert sc.day_rows(TODAY, allow_fetch=False) is not None      # served from memory
    assert len(fake["calls"]) == 1                                # one shared request for both consumers


def test_day_rows_unknown_when_the_fetch_fails(fake):
    fake["payload"] = RuntimeError("down")
    assert sc.day_rows(TODAY) is None
    fake["payload"] = {"not": "a list"}
    sc.reset_cache()
    assert sc.day_rows(TODAY) is None


# --- batch review 20 -------------------------------------------------------------------------

def test_br001_dotted_and_dashed_spellings_match_both_ways(fake):
    fake["payload"] = [_row("BRK-B", "2026-12-02", 4, 5), _row("BF.B", "2026-12-01", 2, 1)]
    assert sc.splits_between("BRK.B", date(2026, 11, 30), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    assert sc.splits_between("brk/b", date(2026, 11, 30), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    assert sc.splits_between("BF-B", date(2026, 11, 30), TODAY, allow_fetch=True) == [date(2026, 12, 1)]
    assert sc.canonical_symbol(" brk.b ") == "BRK-B"


def test_br001_paper_corporate_actions_shares_the_helper():
    from execution import paper_corporate_actions as pca

    assert pca.canonical_symbol("BRK.B") == sc.canonical_symbol("BRK.B") == "BRK-B"
    assert pca.canonical_symbol is sc.canonical_symbol


def test_br002_no_fetch_read_does_not_wait_for_a_fetching_thread(fake):
    held, release = threading.Event(), threading.Event()

    def _holder():
        with sc._LOCK:
            held.set()
            release.wait(10)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert held.wait(5)
    result = {}

    def _reader():
        t0 = time.monotonic()
        result["out"] = sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=False)
        result["elapsed"] = time.monotonic() - t0

    r = threading.Thread(target=_reader, daemon=True)
    r.start()
    r.join(3)
    release.set()
    t.join(5)
    assert not r.is_alive(), "the no-fetch read blocked on the fetch lock"
    assert result["out"] is None and result["elapsed"] < 1.0


def test_br002_no_fetch_read_still_serves_the_disk_copy_when_the_lock_is_free(fake):
    fake["payload"] = [_row("AAA", "2026-12-02", 2, 1)]
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=True) == [date(2026, 12, 2)]
    sc._STATE.clear()                                    # a restart: only the disk copy remains
    assert sc.splits_between("AAA", date(2026, 12, 1), TODAY, allow_fetch=False) == [date(2026, 12, 2)]
    assert fake["calls"] == [(sc.window_start(TODAY).isoformat(), TODAY.isoformat())]


def test_br003_dropped_rows_are_counted_in_one_warning(caplog):
    payload = [_row("GOOD", "2026-12-02", 2, 1), _row("BADDATE", "nope", 2, 1),
               _row("ZERO", "2026-12-02", 2, 0)]
    with caplog.at_level("WARNING", logger=sc.logger.name):
        rows = sc.parse_rows(payload)
    assert [r["symbol"] for r in rows] == ["GOOD"]
    msgs = [r.getMessage() for r in caplog.records if "splits-calendar" in r.getMessage()]
    assert len(msgs) == 1 and "2 row(s) dropped" in msgs[0]


def test_br003_clean_payload_logs_nothing(caplog):
    with caplog.at_level("WARNING", logger=sc.logger.name):
        sc.parse_rows([_row("GOOD", "2026-12-02", 2, 1)])
    assert not caplog.records
