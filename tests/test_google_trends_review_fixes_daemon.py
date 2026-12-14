"""Daemon and store halves of the 2026-12-14 Google Trends review fixes
(``.claude/google_trends_review_fixes_implementation_plan.md``, agent A).

Findings covered: 1 (a failed splice is retried on the next pass; a stored-
series DB error is an ordinary, cheap error), 2 (batch + raw windows +
stitched series in one transaction; a prune error is not a failed attempt),
10 (the hourly cap is checked before the universe is built; the overrun poll
starts the pass at most once), and the daemon halves of 4/11 (client errors
and cut-short downloads), 7 (one client per pass) and 5 (the degenerate-seam
guard is asked for on full stitches).

The client (``fetch_windows``, ``build_client``) is faked here (no pytrends,
no network), and so is the stitcher where a degenerate seam is needed.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import desktop.daemon_runtime as daemon_runtime
from data.google_trends_client import plan_windows
from data.trends_store import (
    BATCH_COMPLETE,
    BATCH_FAILED,
    BATCH_KIND_FULL,
    BATCH_KIND_INCREMENTAL,
    BATCH_PARTIAL,
    RATE_LIMIT_REASON,
    TrendsStore,
    batch_window_id,
    is_rate_limited_reason,
    new_batch_id,
)
from desktop.daemon_runtime import (
    INCREMENTAL_SPLICE_FAILED,
    STORED_SERIES_READ_FAILED,
    OrchestratorDaemon,
    RunRecord,
    RunState,
    _ASVI_BASELINE_GUARD_DAYS,
    _google_trends_due_terms,
    _google_trends_retry_soon,
)
from settings import settings

NOW = datetime(2026, 12, 14, 12, 0)


# ── fakes ────────────────────────────────────────────────────────────────────

class _Result:
    def __init__(self, windows=(), cut_short=False, client_error=None):
        self.windows = list(windows)
        self.cut_short = cut_short
        self.client_error = client_error


def _windows(start_date, end_date, window_days=90, overlap_days=30, **_):
    planned = plan_windows(
        datetime.strptime(start_date, "%Y-%m-%d"),
        datetime.strptime(end_date, "%Y-%m-%d"),
        window_days, overlap_days,
    )
    out = []
    for i, (a, b) in enumerate(planned):
        idx = pd.date_range(a, b, freq="D")
        raw = 20.0 + 10.0 * np.sin(np.arange(len(idx)) / 9.0 + i)
        out.append(pd.Series(100.0 * raw / raw.max(), index=idx))
    return out


class _Client:
    """Records every fetch_windows call; ``plan`` maps a term to a callable
    returning a ``_Result`` (default: every planned window)."""

    def __init__(self, plan=None, build=None):
        self.plan = plan or {}
        self.calls: list[tuple[str, str, object]] = []
        self.builds = 0
        self._build = build

    def build_client(self):
        self.builds += 1
        if self._build is not None:
            return self._build()
        return object()

    def fetch_windows(self, term, start_date, end_date, window_days=90, overlap_days=30, *, client=None):
        self.calls.append((term, start_date, client))
        fn = self.plan.get(term)
        if fn is not None:
            return fn(term, start_date, end_date, window_days, overlap_days)
        return _Result(_windows(start_date, end_date, window_days, overlap_days))


@pytest.fixture
def trends_settings(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 168.0)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_WINDOW_DAYS", 90)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_OVERLAP_DAYS", 30)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_MAX_TERMS_PER_PASS", 10)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_RAW_RETENTION_BATCHES", 14)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_FULL_REFRESH_DAYS", 14)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS", 30)
    monkeypatch.setattr("data.google_trends_client._consecutive_failures", 0)
    monkeypatch.setattr("data.google_trends_client._cooldown_until", 0.0)


@pytest.fixture
def store(monkeypatch):
    shared = TrendsStore()
    monkeypatch.setattr("data.trends_store.TrendsStore", lambda *a, **k: shared)
    # Several passes back to back in one test: the hourly cap has its own tests.
    monkeypatch.setattr(shared, "count_batches_since", lambda since: 0)
    return shared


@pytest.fixture
def client(monkeypatch):
    import data.google_trends_client as client_mod

    fake = _Client()
    monkeypatch.setattr(client_mod, "fetch_windows", fake.fetch_windows)
    monkeypatch.setattr(client_mod, "build_client", fake.build_client)
    monkeypatch.setattr(client_mod, "is_in_cooldown", lambda: False)
    return fake


def _daemon(universe):
    d = OrchestratorDaemon()
    d._google_trends_universe = lambda: list(universe)
    return d


def _seed_full(store, term, *, started=None):
    """A complete full batch from just now plus a stored series reaching today,
    so the term's next download is incremental."""
    started = started or datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    today = datetime.now(timezone.utc).date()
    rows = [{"date": today - timedelta(days=k), "value": 50.0 + (k % 7)} for k in range(200)][::-1]
    store.record_batch(
        batch_id=new_batch_id(BATCH_KIND_FULL), query_term=term, started_at=started,
        finished_at=started, windows_expected=6, windows=[], status=BATCH_COMPLETE,
        stitched_rows=rows, stitched_at=started,
    )
    return rows


def _age_attempts(store, term, hours):
    from data.trends_store import TrendsDownloadBatch

    with store.Session() as s:
        for b in s.query(TrendsDownloadBatch).filter_by(query_term=term).all():
            b.started_at = b.started_at - timedelta(hours=hours)
        s.commit()


# ── finding 1: a failed splice is retried soon, not a week later ─────────────

def test_retry_soon_reasons():
    assert _google_trends_retry_soon(f"{INCREMENTAL_SPLICE_FAILED}: too little overlap")
    assert _google_trends_retry_soon(f"{STORED_SERIES_READ_FAILED}: OperationalError: locked")
    assert not _google_trends_retry_soon("stitch failed: ValueError: x")
    assert not _google_trends_retry_soon("error: RuntimeError: boom")
    assert not _google_trends_retry_soon(None)


def test_splice_failed_term_is_due_at_once_behind_rate_limited_terms():
    attempts = {
        "SPL": {"attempt": NOW - timedelta(minutes=5), "rate_limited": False,
                "reason": f"{INCREMENTAL_SPLICE_FAILED}: boom; full download next"},
        "LIM": {"attempt": NOW - timedelta(minutes=5), "rate_limited": True,
                "reason": RATE_LIMIT_REASON},
        "OK": {"attempt": NOW - timedelta(minutes=5), "rate_limited": False, "reason": None},
        "OLD": {"attempt": NOW - timedelta(hours=200), "rate_limited": False, "reason": None},
    }
    got = _google_trends_due_terms(
        ["OK", "OLD", "SPL", "LIM"], attempts, NOW, interval_hours=168, max_terms=10,
    )
    assert got == ["LIM", "SPL", "OLD"]


def test_splice_failed_term_still_respects_the_hourly_cap():
    attempts = {"SPL": {"attempt": NOW, "rate_limited": False,
                        "reason": f"{INCREMENTAL_SPLICE_FAILED}: x"}}
    assert _google_trends_due_terms(
        ["SPL"], attempts, NOW, interval_hours=168, max_terms=10,
        hourly_cap=3, started_last_hour=3,
    ) == []


def _make_due(store, term, monkeypatch):
    """Make the seeded term due (1 h interval, its attempt 2 h old) while its
    full download stays young enough for an incremental refresh."""
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 1.0)
    _age_attempts(store, term, 2)


def test_failed_splice_gets_its_full_download_on_the_next_pass(
    trends_settings, store, client, monkeypatch,
):
    before = _seed_full(store, "AAL")
    _make_due(store, "AAL", monkeypatch)

    def zero(term, start, end, wd, od):
        return _Result([w * 0.0 for w in _windows(start, end, wd, od)])

    client.plan["AAL"] = zero
    _daemon(["AAL"]).maybe_refresh_google_trends()
    failed = store.latest_batch("AAL", complete_only=False)
    assert failed["kind"] == BATCH_KIND_INCREMENTAL and failed["status"] == BATCH_FAILED
    assert failed["reason"].startswith(INCREMENTAL_SPLICE_FAILED)
    assert store.get_stitched_series("AAL") == before

    # 168 h interval, yet the very next pass downloads it again, in full.
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 168.0)
    client.plan.clear()
    client.calls.clear()
    _daemon(["AAL"]).maybe_refresh_google_trends()
    assert len(client.calls) == 1
    latest = store.latest_batch("AAL", complete_only=False)
    assert latest["kind"] == BATCH_KIND_FULL and latest["status"] == BATCH_COMPLETE

    # And it does not loop: a complete full download waits the interval.
    client.calls.clear()
    _daemon(["AAL"]).maybe_refresh_google_trends()
    assert client.calls == []


def test_stored_series_db_error_is_an_ordinary_error_not_a_splice_failure(
    trends_settings, store, client, monkeypatch,
):
    before = _seed_full(store, "AAL")
    _make_due(store, "AAL", monkeypatch)

    def broken(term):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "get_stitched_series_strict", broken)
    _daemon(["AAL"]).maybe_refresh_google_trends()

    assert client.calls == []  # read before the fetch: Google is not asked
    batch = store.latest_batch("AAL", complete_only=False)
    assert batch["status"] == BATCH_FAILED
    assert batch["reason"].startswith(STORED_SERIES_READ_FAILED)
    assert "database is locked" in batch["reason"]
    assert not batch["reason"].startswith(INCREMENTAL_SPLICE_FAILED)
    assert store.get_stitched_series("AAL") == before

    # Retried on the next pass (168 h interval notwithstanding), and still
    # incremental (nothing was wrong with the term's data).
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 168.0)
    with monkeypatch.context() as m:
        m.setattr(store, "get_stitched_series_strict", TrendsStore.get_stitched_series_strict.__get__(store))
        _daemon(["AAL"]).maybe_refresh_google_trends()
    assert len(client.calls) == 1
    latest = store.latest_batch("AAL", complete_only=False)
    assert latest["kind"] == BATCH_KIND_INCREMENTAL and latest["status"] == BATCH_COMPLETE


def test_strict_read_raises_where_the_lenient_read_returns_empty(monkeypatch):
    s = TrendsStore()
    s.save_stitched_series("AAL", [{"date": date(2026, 1, 1), "value": 1.0}], datetime(2026, 1, 2))
    assert s.get_stitched_series_strict("AAL") == [{"date": date(2026, 1, 1), "value": 1.0}]
    assert s.get_stitched_series_strict("NONE") == []

    def boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(s, "Session", boom)
    assert s.get_stitched_series("AAL") == []
    with pytest.raises(RuntimeError, match="no db"):
        s.get_stitched_series_strict("AAL")


# ── finding 2: one transaction; prune errors are housekeeping ────────────────

def _rows(n, start=date(2026, 1, 1), value=10.0):
    return [{"date": start + timedelta(days=k), "value": value + k} for k in range(n)]


def test_record_batch_writes_batch_windows_and_series_together():
    s = TrendsStore()
    s.save_stitched_series("AAL", _rows(5, value=1.0), datetime(2026, 1, 2))
    t = datetime(2026, 3, 1)
    wid = batch_window_id("b1", date(2026, 1, 1), date(2026, 1, 3))
    s.record_batch(
        batch_id="b1", query_term="AAL", started_at=t, finished_at=t, windows_expected=1,
        windows=[(wid, _rows(3))], status=BATCH_COMPLETE, stitched_rows=_rows(3, value=50.0),
    )
    assert s.latest_batch("AAL")["batch_id"] == "b1"
    assert s.get_stitched_series("AAL") == _rows(3, value=50.0)  # replaced, not merged
    assert {r["stitched_at"] for r in s.get_stitched_rows("AAL")} == {t}
    assert len(s.load_raw_windows("AAL")) == 3


def test_record_batch_series_failure_rolls_back_the_batch_row():
    s = TrendsStore()
    s.save_stitched_series("AAL", _rows(5, value=1.0), datetime(2026, 1, 2))
    t = datetime(2026, 3, 1)
    dup = _rows(2) + _rows(1)  # duplicate primary key (term, date) -> IntegrityError
    wid = batch_window_id("b1", date(2026, 1, 1), date(2026, 1, 3))
    with pytest.raises(Exception):
        s.record_batch(
            batch_id="b1", query_term="AAL", started_at=t, finished_at=t, windows_expected=1,
            windows=[(wid, _rows(3))], status=BATCH_COMPLETE, stitched_rows=dup,
        )
    assert s.latest_batch("AAL", complete_only=False) is None
    assert s.load_raw_windows("AAL") == []
    assert s.get_stitched_series("AAL") == _rows(5, value=1.0)


@pytest.mark.parametrize("status,rows,match", [
    (BATCH_COMPLETE, [], "empty"),
    (BATCH_FAILED, _rows(2), "complete batch"),
])
def test_record_batch_refuses_bad_series_before_writing(status, rows, match):
    s = TrendsStore()
    s.save_stitched_series("AAL", _rows(5, value=1.0), datetime(2026, 1, 2))
    t = datetime(2026, 3, 1)
    with pytest.raises(ValueError, match=match):
        s.record_batch(
            batch_id="b1", query_term="AAL", started_at=t, finished_at=t, windows_expected=1,
            windows=[], status=status, stitched_rows=rows,
        )
    assert s.latest_batch("AAL", complete_only=False) is None
    assert s.get_stitched_series("AAL") == _rows(5, value=1.0)


def test_failed_write_leaves_one_failed_batch_and_the_old_series(
    trends_settings, store, client, monkeypatch,
):
    seeded = _rows(5, value=1.0)
    store.save_stitched_series("AAL", seeded, datetime(2026, 1, 2))
    real = store.record_batch
    calls = {"n": 0}

    def flaky(**kw):
        calls["n"] += 1
        if kw.get("stitched_rows"):
            raise RuntimeError("disk full")
        return real(**kw)

    monkeypatch.setattr(store, "record_batch", flaky)
    _daemon(["AAL"]).maybe_refresh_google_trends()

    from data.trends_store import TrendsDownloadBatch

    with store.Session() as s:
        rows = s.query(TrendsDownloadBatch).filter_by(query_term="AAL").all()
    assert [(r.status, r.reason.startswith("error: RuntimeError: disk full")) for r in rows] == [
        (BATCH_FAILED, True)
    ]
    assert store.get_stitched_series("AAL") == seeded


def test_prune_error_is_logged_and_never_a_failed_attempt(
    trends_settings, store, client, monkeypatch, caplog,
):
    def boom(term, keep):
        raise RuntimeError("prune exploded")

    monkeypatch.setattr(store, "prune_raw_batches", boom)
    with caplog.at_level("WARNING", logger="OrchestratorDaemon"):
        _daemon(["AAL", "ABR"]).maybe_refresh_google_trends()
    for term in ("AAL", "ABR"):
        assert store.latest_batch(term, complete_only=False)["status"] == BATCH_COMPLETE
    assert store.get_stitched_series("AAL")
    assert "could not prune raw batches" in caplog.text


# ── finding 10: cheap cap check first; overrun poll starts it once ───────────

def test_cap_used_up_skips_the_universe_build(trends_settings, store, client, monkeypatch):
    d = _daemon(["A", "B", "C"])
    d._trends_universe_size = 168  # cap = ceil(168 / 168) + 1 = 2
    built = {"n": 0}

    def universe():
        built["n"] += 1
        return ["A"]

    d._google_trends_universe = universe
    monkeypatch.setattr(store, "count_batches_since", lambda since: 2)
    monkeypatch.setattr(store, "last_attempts", lambda: pytest.fail("last_attempts read"))
    d.maybe_refresh_google_trends()
    assert built["n"] == 0 and client.calls == []

    # Room in the hour: the universe is built and the size cached.
    monkeypatch.setattr(store, "count_batches_since", lambda since: 1)
    with monkeypatch.context() as m:
        m.setattr(store, "last_attempts", lambda: {})
        d.maybe_refresh_google_trends()
    assert built["n"] == 1 and d._trends_universe_size == 1


def test_unreadable_count_still_fails_closed_before_the_universe(trends_settings, store, client, monkeypatch):
    d = _daemon(["A"])
    d._google_trends_universe = lambda: pytest.fail("universe built")
    monkeypatch.setattr(store, "count_batches_since", lambda since: None)
    d.maybe_refresh_google_trends()
    assert client.calls == []


def test_overrun_poll_starts_the_trends_pass_at_most_once(monkeypatch):
    monkeypatch.setattr(daemon_runtime, "_INTERVAL_OVERRUN_POLL_SECONDS", 0.01)
    polls = {"n": 0, "trends": 0}
    deadline = time.monotonic() + 2.0

    class _Running(OrchestratorDaemon):
        @property
        def is_running(self) -> bool:
            return polls["n"] < 5 and time.monotonic() < deadline

    d = _Running()
    d._run_history["r1"] = RunRecord(
        run_id="r1", state=RunState.RUNNING, started_at=datetime.now(timezone.utc),
        finished_at=None, duration_seconds=None, error=None, reason="interval",
    )
    monkeypatch.setattr(d, "_start_background_stall_check", lambda: polls.__setitem__("n", polls["n"] + 1))
    monkeypatch.setattr(d, "_start_background_memory_check", lambda: None)
    monkeypatch.setattr(
        d, "_start_background_google_trends_refresh",
        lambda: polls.__setitem__("trends", polls["trends"] + 1),
    )
    monkeypatch.setattr(d, "maybe_run_scheduled_robinhood_login", lambda: None)
    assert d._wait_for_interval_overrun("r1") is True
    assert polls["n"] == 5 and polls["trends"] == 1


# ── findings 4/7/11: client errors, one client per pass, cut-short downloads ─

def test_one_client_is_built_per_pass_and_shared(trends_settings, store, client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 0.0)  # uncapped
    _daemon(["A", "B", "C"]).maybe_refresh_google_trends()
    assert client.builds == 1
    assert [c[0] for c in client.calls] == ["A", "B", "C"]
    assert len({id(c[2]) for c in client.calls}) == 1 and client.calls[0][2] is not None


def test_client_build_failure_stops_the_pass_and_stays_retryable(
    trends_settings, store, client, monkeypatch,
):
    import data.google_trends_client as client_mod

    monkeypatch.setattr(client_mod, "build_client", lambda: None)
    _daemon(["A", "B"]).maybe_refresh_google_trends()
    assert client.calls == []
    a = store.latest_batch("A", complete_only=False)
    assert a["status"] == BATCH_FAILED and is_rate_limited_reason(a["reason"])
    assert "client unavailable" in a["reason"]
    assert store.latest_batch("B", complete_only=False) is None
    assert store.last_attempts()["A"]["rate_limited"] is True


def test_client_error_records_failed_retryable_and_stops_the_pass(trends_settings, store, client):
    client.plan["A"] = lambda *a: _Result([], client_error="ConnectionError: network down")
    _daemon(["A", "B"]).maybe_refresh_google_trends()
    assert [c[0] for c in client.calls] == ["A"]
    a = store.latest_batch("A", complete_only=False)
    assert a["status"] == BATCH_FAILED
    assert a["reason"] == f"{RATE_LIMIT_REASON}: client unavailable: ConnectionError: network down"
    assert is_rate_limited_reason(a["reason"])
    assert store.latest_batch("B", complete_only=False) is None


def test_cut_short_download_keeps_its_windows_as_a_partial_batch(trends_settings, store, client):
    seeded = _rows(5, value=1.0)
    store.save_stitched_series("A", seeded, datetime(2026, 1, 2))
    client.plan["A"] = lambda t, s, e, wd, od: _Result(_windows(s, e, wd, od)[:4], cut_short=True)
    _daemon(["A", "B"]).maybe_refresh_google_trends()
    assert [c[0] for c in client.calls] == ["A"]  # pass stopped
    batch = store.latest_batch("A", complete_only=False)
    assert batch["status"] == BATCH_PARTIAL
    assert batch["windows_fetched"] == 4
    assert batch["reason"] == f"4 of 6 windows returned; {RATE_LIMIT_REASON} opened"
    assert store.last_attempts()["A"]["rate_limited"] is True
    assert len({r.window_id for r in store.load_batch_windows(batch["batch_id"])}) == 4
    assert store.get_stitched_series("A") == seeded


# ── finding 5: the full stitch asks for the degenerate-seam guard ────────────

def test_guard_days_cover_the_default_asvi_baseline():
    import inspect

    from data.trends_stitcher import ASVICalculator

    lookback = inspect.signature(ASVICalculator.compute_asvi).parameters["lookback_weeks"].default
    assert _ASVI_BASELINE_GUARD_DAYS == lookback * 7 + 1


def test_full_stitch_passes_the_guard_and_a_degenerate_seam_fails_the_batch(
    trends_settings, store, client, monkeypatch,
):
    from data.trends_stitcher import DegenerateSeamError, GoogleTrendsStitcher

    seeded = _rows(5, value=1.0)
    store.save_stitched_series("A", seeded, datetime(2026, 1, 2))
    seen = {}

    def fake_stitch(intervals, *, fail_on_degenerate_seam_within_days=None):
        seen["days"] = fail_on_degenerate_seam_within_days
        raise DegenerateSeamError("seam 2026-11-01 has no volume")

    monkeypatch.setattr(GoogleTrendsStitcher, "stitch_multiple_intervals", staticmethod(fake_stitch))
    _daemon(["A"]).maybe_refresh_google_trends()
    assert seen["days"] == _ASVI_BASELINE_GUARD_DAYS
    batch = store.latest_batch("A", complete_only=False)
    assert batch["status"] == BATCH_FAILED
    assert batch["reason"].startswith("stitch failed: DegenerateSeamError")
    assert store.get_stitched_series("A") == seeded
