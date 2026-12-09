"""FMP PR 4, item L: usage-ledger rows carry the request's symbol, its
``from``/``to`` window and the calling code site (``data/fmp_usage.py``), so a
one-bar top-up and a wide history pull can be told apart.

Offline: the root conftest points the ledger at a per-test dir; ``requests.get``
is patched. Plan: ``.claude/fmp_pr4_bars_no_refetch_implementation_plan.md``.
"""
from __future__ import annotations

import contextlib
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from data import fmp_client, fmp_usage
from settings import settings


@pytest.fixture
def meter(monkeypatch):
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_API_KEY", "k")
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)


def _rows():
    with contextlib.closing(fmp_usage._connect(fmp_usage.ADMISSION_BUSY_TIMEOUT_SECONDS)) as c:
        return c.execute(
            "SELECT path, bytes, symbol, from_date, to_date, caller FROM requests ORDER BY rowid"
        ).fetchall()


def _ok_response(body: bytes = b"[]"):
    resp = MagicMock(status_code=200, content=body, headers={"Content-Length": str(len(body))})
    resp.json.return_value = []
    return resp


def _caller_of_test():
    """A non-plumbing caller frame (this test module)."""
    return fmp_client.historical_eod("AAPL", variant="dividend-adjusted",
                                     from_date="2026-11-20", to_date="2026-11-30")


class TestAttributionColumns:
    def test_eod_row_carries_symbol_window_and_caller(self, meter):
        with patch("data.fmp_client.requests.get", return_value=_ok_response()):
            _caller_of_test()
        (path, nbytes, symbol, frm, to, caller), = _rows()
        assert path.startswith("historical-price-eod/")
        assert (symbol, frm, to) == ("AAPL", "2026-11-20", "2026-11-30")
        assert caller == f"{__name__}:_caller_of_test"

    def test_request_without_a_window_leaves_the_columns_null(self, meter):
        with patch("data.fmp_client.requests.get", return_value=_ok_response()):
            fmp_client.quote("MSFT")
        (_path, _b, symbol, frm, to, caller), = _rows()
        assert symbol == "MSFT" and frm is None and to is None
        assert caller and caller.startswith(__name__ + ":")

    def test_transport_error_row_is_attributed_too(self, meter):
        with patch("data.fmp_client.requests.get", side_effect=OSError("down")):
            with pytest.raises(fmp_client.FMPUnavailable):
                fmp_client.intraday("SPY", "1hour", from_date="2026-11-01", to_date="2026-11-30")
        (_path, nbytes, symbol, frm, to, _caller), = _rows()
        assert nbytes is None and (symbol, frm, to) == ("SPY", "2026-11-01", "2026-11-30")


class TestMigration:
    def test_an_old_schema_ledger_gains_the_columns_and_keeps_its_rows(self, meter):
        path = fmp_usage.ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(path))) as c:
            c.execute("CREATE TABLE requests (ts REAL NOT NULL, pid INTEGER, label TEXT, job_id TEXT, "
                      "path TEXT, bytes INTEGER, content_length INTEGER, status INTEGER, kind TEXT)")
            c.execute("INSERT INTO requests VALUES (1.0, 1, 'daemon', NULL, 'quote', 10, 10, 200, NULL)")
            c.commit()
        fmp_usage.reset_state()
        fmp_usage.record("profile", nbytes=5, status=200, symbol="AAPL", caller="x:y")
        rows = _rows()
        assert rows[0] == ("quote", 10, None, None, None, None)  # old row reads NULL
        assert rows[1] == ("profile", 5, "AAPL", None, None, "x:y")

    def test_migration_is_idempotent_and_tolerates_a_concurrent_add(self, meter):
        with contextlib.closing(fmp_usage._connect()) as c:
            fmp_usage._migrate_requests_columns(c)  # all present: a no-op
            cols = [r[1] for r in c.execute("PRAGMA table_info(requests)")]
        for col in fmp_usage._ATTRIBUTION_COLUMNS:
            assert cols.count(col) == 1


class TestNeverFailsARequest:
    def test_a_ledger_error_drops_the_row_and_the_request_still_returns(self, meter, monkeypatch):
        def _boom(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(fmp_usage, "_connect", _boom)
        with patch("data.fmp_client.requests.get", return_value=_ok_response()):
            assert fmp_client.quote("AAPL") == []

    def test_caller_label_never_raises(self, monkeypatch):
        def _no_frames(*a, **k):
            raise ValueError("call stack is not deep enough")

        monkeypatch.setattr(fmp_usage.sys, "_getframe", _no_frames)
        assert fmp_usage.caller_label() is None

    def test_long_values_are_bounded(self, meter):
        fmp_usage.record("quote", nbytes=1, symbol="S" * 500, from_date="d" * 100, caller="c" * 999)
        (_p, _b, symbol, frm, _to, caller), = _rows()
        assert len(symbol) == 64 and len(frm) == 32 and len(caller) == 200


class TestAttributedTo:
    """``fmp_usage.attributed_to`` names the caller for requests made on a pool
    thread, whose stack holds only plumbing; a real caller always wins."""

    @staticmethod
    def _ask():
        # caller_label(skip=1) starts at the frame that called _ask.
        return fmp_usage.caller_label()

    def test_override_applies_only_when_the_stack_has_no_real_caller(self, monkeypatch):
        monkeypatch.setattr(fmp_usage, "_is_plumbing", lambda module: True)
        fallback = self._ask()                     # first frame outside fmp_client
        assert fallback != "pilots.price_provider:_fetch_latest_prices"
        with fmp_usage.attributed_to("pilots.price_provider:_fetch_latest_prices"):
            assert self._ask() == "pilots.price_provider:_fetch_latest_prices"
        assert self._ask() == fallback

    def test_a_real_caller_on_the_stack_is_never_relabelled(self):
        honest = self._ask()
        assert honest and honest.endswith(":test_a_real_caller_on_the_stack_is_never_relabelled")
        with fmp_usage.attributed_to("somebody.else:fn"):
            assert self._ask() == honest

    def test_nests_restores_and_none_keeps_the_outer_label(self, monkeypatch):
        monkeypatch.setattr(fmp_usage, "_is_plumbing", lambda module: True)
        fallback = self._ask()
        with fmp_usage.attributed_to("outer:a"):
            with fmp_usage.attributed_to(None):
                assert self._ask() == "outer:a"
            with fmp_usage.attributed_to("inner:b"):
                assert self._ask() == "inner:b"
            assert self._ask() == "outer:a"
        assert self._ask() == fallback

    def test_the_label_is_per_thread(self, monkeypatch):
        import threading as _threading

        monkeypatch.setattr(fmp_usage, "_is_plumbing", lambda module: True)
        seen: list = []
        with fmp_usage.attributed_to("main:only"):
            t = _threading.Thread(target=lambda: seen.append(fmp_usage.caller_label(skip=0)))
            t.start()
            t.join()
        assert seen and seen[0] != "main:only"


# ── elapsed_ms (2026-12-07): the HTTP round trip, to tell FMP latency from our
# own throttle queueing (the two-worker quote pass investigation). ──────────────

def _elapsed_rows():
    with contextlib.closing(fmp_usage._connect(fmp_usage.ADMISSION_BUSY_TIMEOUT_SECONDS)) as c:
        return [r[0] for r in c.execute("SELECT elapsed_ms FROM requests ORDER BY rowid")]


@pytest.fixture
def stopwatch(monkeypatch):
    """``fmp_client``'s round-trip stopwatch: each read returns the next value;
    the throttle uses ``time.monotonic`` and is unaffected."""
    reads = iter([100.0, 100.4235, 200.0, 200.05])
    monkeypatch.setattr(fmp_client, "_perf_counter", lambda: next(reads))
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)


class TestElapsedMs:
    def test_a_response_row_carries_its_round_trip(self, meter, stopwatch):
        with patch("data.fmp_client.requests.get", return_value=_ok_response()):
            fmp_client.quote("AAPL")
        assert _elapsed_rows() == [423.5]

    def test_a_transport_error_row_carries_how_long_it_took_to_fail(self, meter, stopwatch):
        with patch("data.fmp_client.requests.get", side_effect=OSError("down")):
            with pytest.raises(fmp_client.FMPUnavailable):
                fmp_client.quote("AAPL")
        assert _elapsed_rows() == [423.5]

    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -1.0, "x"])
    def test_an_unmeasured_value_is_null_never_a_guess(self, meter, bad):
        fmp_usage.record("quote", nbytes=1, status=200, elapsed_ms=bad)
        assert _elapsed_rows() == [None]

    def test_an_old_ledger_gains_a_real_column_and_old_rows_read_null(self, meter):
        path = fmp_usage.ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(path))) as c:
            c.execute("CREATE TABLE requests (ts REAL NOT NULL, pid INTEGER, label TEXT, job_id TEXT, "
                      "path TEXT, bytes INTEGER, content_length INTEGER, status INTEGER, kind TEXT, "
                      "symbol TEXT, from_date TEXT, to_date TEXT, caller TEXT)")
            c.execute("INSERT INTO requests VALUES (1.0, 1, 'daemon', NULL, 'quote', 10, 10, 200, NULL, "
                      "'AAPL', NULL, NULL, 'x:y')")
            c.commit()
        fmp_usage.reset_state()
        fmp_usage.record("quote", nbytes=5, status=200, elapsed_ms=312.04)
        assert _elapsed_rows() == [None, 312.0]
        with contextlib.closing(fmp_usage._connect()) as c:
            types = {r[1]: r[2] for r in c.execute("PRAGMA table_info(requests)")}
        assert types["elapsed_ms"] == "REAL"

    def test_every_added_column_appears_once_after_repeat_migrations(self, meter):
        with contextlib.closing(fmp_usage._connect()) as c:
            fmp_usage._migrate_requests_columns(c)
            fmp_usage._migrate_requests_columns(c)
            cols = [r[1] for r in c.execute("PRAGMA table_info(requests)")]
        for col, _type in fmp_usage._ADDED_COLUMNS:
            assert cols.count(col) == 1


class TestElapsedMsStaleConnectionReplay:
    """Batch review 26 br003: when ``_http_get`` replays once on a fresh connection
    because the pooled one had been closed, the row times the replay, not the dead
    connection's failure plus the new handshake."""

    def test_the_row_times_the_replay_only(self, meter, monkeypatch):
        import requests

        monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        reads = iter([100.0, 100.3, 100.4235])   # sent, replay sent, body received
        monkeypatch.setattr(fmp_client, "_perf_counter", lambda: next(reads))

        class _Dead:
            def get(self, *a, **k):
                raise requests.exceptions.ConnectionError("closed by peer")

            def close(self):
                pass

        class _Fresh:
            def get(self, *a, **k):
                return _ok_response()

            def close(self):
                pass

        monkeypatch.setattr(fmp_client._http_local, "session", _Dead(), raising=False)
        monkeypatch.setattr(fmp_client._http_local, "used", True, raising=False)
        monkeypatch.setattr(fmp_client, "_new_http_session", lambda: _Fresh())
        try:
            fmp_client.quote("AAPL")
        finally:
            fmp_client._http_local.session = None
            fmp_client._http_local.replay_sent = None
        assert _elapsed_rows() == [123.5]        # 100.4235 - 100.3, not - 100.0

    def test_a_failed_replay_is_timed_from_the_replay_too(self, meter, monkeypatch):
        """Batch review 27 br002: the replay itself fails (ConnectionError on the
        fresh connection). The one transport row must time that replay, not the
        dead connection's failure plus the handshake plus the failed replay."""
        import requests

        monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        reads = iter([100.0, 100.3, 100.4235])   # sent, replay sent, replay failed
        monkeypatch.setattr(fmp_client, "_perf_counter", lambda: next(reads))

        class _Down:
            def get(self, *a, **k):
                raise requests.exceptions.ConnectionError("closed by peer")

            def close(self):
                pass

        monkeypatch.setattr(fmp_client._http_local, "session", _Down(), raising=False)
        monkeypatch.setattr(fmp_client._http_local, "used", True, raising=False)
        monkeypatch.setattr(fmp_client, "_new_http_session", lambda: _Down())
        try:
            with pytest.raises(fmp_client.FMPUnavailable):
                fmp_client.quote("AAPL")
        finally:
            fmp_client._http_local.session = None
            fmp_client._http_local.replay_sent = None
        assert _elapsed_rows() == [123.5]        # 100.4235 - 100.3, not - 100.0

    def test_an_ordinary_request_is_unchanged_after_a_replay(self, meter, stopwatch):
        fmp_client._http_local.replay_sent = 50.0  # left over from an earlier replay
        with patch("data.fmp_client.requests.get", return_value=_ok_response()):
            fmp_client.quote("AAPL")
        assert _elapsed_rows() == [423.5]
