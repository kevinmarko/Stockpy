"""tests/test_fmp_usage.py -- the FMP byte ledger, bulk-job admission, the
anchor and the plan boost (``data/fmp_usage.py``, FMP plan PR 2a).

Offline. Every test runs against the per-test ledger root the root conftest
sets (``_isolate_fmp_usage_in_tests``) with the meter switched back on, and an
injected clock (``fmp_usage._clock``): nothing here reads wall time.
"""
from __future__ import annotations

import contextlib
import logging
import multiprocessing
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from data import fmp_client, fmp_usage
from settings import settings

ET = ZoneInfo("America/New_York")
MB = fmp_usage.MB
DAY = 86400.0


def _ts(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


class Clock:
    def __init__(self, text: str) -> None:
        self.now = _ts(text)

    def __call__(self) -> float:
        return self.now

    def set(self, text: str) -> None:
        self.now = _ts(text)

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = Clock("2026-12-05T21:00:00-05:00")  # a Saturday evening: inside bulk hours
    monkeypatch.setattr(fmp_usage, "_clock", c)
    return c


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(fmp_usage, "_alert", lambda key, level, msg: sent.append((key, level, msg)))
    return sent


@pytest.fixture
def meter(monkeypatch, clock, alerts):
    """Meter on, base plan 20 GB, no boost, default bulk budgets."""
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_PLAN_30D_LIMIT_MB", 20000)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_MB", 0)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", None)
    monkeypatch.setattr(settings, "FMP_BULK_DAILY_BUDGET_MB", 1500)
    monkeypatch.setattr(settings, "FMP_BULK_WEEKLY_BUDGET_MB", 4000)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(fmp_usage, "_maybe_housekeep", lambda: None)
    return clock


def _conn() -> sqlite3.Connection:
    return fmp_usage._connect(fmp_usage.ADMISSION_BUSY_TIMEOUT_SECONDS)


def _set_started(ts: float) -> None:
    with contextlib.closing(_conn()) as c:
        c.execute("UPDATE meta SET value = ? WHERE key = 'ledger_started'", (repr(ts),))


def _row(ts: float, nbytes: int, *, path: str = "quote", label: str = "daemon",
         job_id=None, kind=None) -> None:
    with contextlib.closing(_conn()) as c:
        c.execute("INSERT INTO requests(ts, pid, label, job_id, path, bytes, content_length, status, kind) "
                  "VALUES (?, 1, ?, ?, ?, ?, NULL, 200, ?)", (ts, label, job_id, path, nbytes, kind))


def _anchor(mb: float, as_of: str) -> None:
    fmp_usage.record_anchor(mb, as_of, "test")


def _ready(clock: Clock, *, anchor_mb: float = 0.0, started_days_ago: float = 10.0) -> None:
    """A ledger that started ``started_days_ago`` days back and an anchor now."""
    _set_started(clock.now - started_days_ago * DAY)
    _anchor(anchor_mb, datetime.fromtimestamp(clock.now, timezone.utc).isoformat())


# ---------------------------------------------------------------------------
# Labels and estimates
# ---------------------------------------------------------------------------
class TestLabel:
    def test_daemon_uvicorn_and_scripts(self):
        mod = MagicMock()
        mod.__spec__ = MagicMock()
        mod.__spec__.name = "desktop.orchestrator_daemon"
        assert fmp_usage.compute_label(["x"], mod) == "daemon"
        mod.__spec__.name = "uvicorn.__main__"
        assert fmp_usage.compute_label(["uvicorn", "api.pilots_api:app", "--port", "8602"], mod) == \
            "uvicorn:api.pilots_api:app"
        mod.__spec__.name = "scripts.lab_backtest"
        assert fmp_usage.compute_label(["lab_backtest.py"], mod) == "script:scripts.lab_backtest"
        plain = MagicMock(spec=[])
        assert fmp_usage.compute_label(["/x/main_orchestrator.py"], plain) == "script:main_orchestrator"


def test_estimate_eod_bytes_is_rows_times_140_times_variants():
    one = fmp_usage.estimate_eod_bytes("2025-01-01", "2025-12-31")
    assert one == 253 * 140  # ceil(365 x 252/365.25) + 1 rows
    assert fmp_usage.estimate_eod_bytes("2025-01-01", "2025-12-31", variants=2) == 2 * one


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------
class TestLedger:
    def test_one_row_per_request_with_bytes_and_status(self, meter, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        resp = MagicMock(status_code=200, content=b"[" + b"1" * 98 + b"]", headers={"Content-Length": "100"})
        resp.json.return_value = [{"symbol": "AAPL"}]
        with patch("data.fmp_client.requests.get", return_value=resp):
            fmp_client.quote("AAPL")
            fmp_client.quote("MSFT")
        with contextlib.closing(_conn()) as c:
            rows = c.execute("SELECT path, bytes, content_length, status, job_id, kind FROM requests").fetchall()
        assert rows == [("quote", 100, 100, 200, None, None)] * 2

    def test_transport_error_is_recorded_with_unknown_bytes(self, meter, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        with patch("data.fmp_client.requests.get", side_effect=ConnectionError("boom")):
            with pytest.raises(fmp_client.FMPUnavailable):
                fmp_client.quote("AAPL")
        with contextlib.closing(_conn()) as c:
            assert c.execute("SELECT bytes, status, kind FROM requests").fetchall() == [(None, None, "transport")]

    def test_a_row_is_dropped_not_waited_for_when_the_ledger_is_locked(self, meter, caplog):
        fmp_usage.record("quote", nbytes=1)  # schema in place
        blocker = sqlite3.connect(str(fmp_usage.ledger_path()), timeout=0.1, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")
        job = fmp_usage.Job(job_id="j", name="t", requested=["A"], admitted=["A"], estimate_bytes=10,
                            allowance_bytes=0, reserved_bytes=10, reason=None, metered=True, forced=False)
        try:
            with caplog.at_level(logging.WARNING, logger="data.fmp_usage"):
                fmp_usage.record("quote", nbytes=7, job=job)  # must not raise or hang
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        assert job.used_bytes == 7  # the job still counts it
        assert any("row dropped" in r.getMessage() for r in caplog.records)
        with contextlib.closing(_conn()) as c:
            assert c.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1

    def test_meter_off_writes_nothing(self, monkeypatch, clock):
        monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", False)
        fmp_usage.record("quote", nbytes=5)
        assert not fmp_usage.ledger_path().exists()
        assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None

    def test_prune_after_35_days(self, meter, monkeypatch):
        monkeypatch.setattr(fmp_usage, "_maybe_housekeep", fmp_usage._maybe_housekeep)
        _row(meter.now - 36 * DAY, 10)
        _row(meter.now - 34 * DAY, 20)
        fmp_usage.housekeep()
        with contextlib.closing(_conn()) as c:
            assert [r[0] for r in c.execute("SELECT bytes FROM requests")] == [20]


# ---------------------------------------------------------------------------
# Runaway cap and refusal causes
# ---------------------------------------------------------------------------
class TestRunawayCap:
    def _label(self, monkeypatch, label):
        monkeypatch.setitem(fmp_usage._PROC, "label", label)

    def test_cap_is_per_label_per_et_day(self, meter, monkeypatch, alerts):
        self._label(monkeypatch, "script:leaky")
        _row(meter.now - 60, 500 * MB, path="historical-price-eod/full", label="script:leaky")
        assert "runaway cap" in fmp_usage.local_cap_refusal("historical-price-eod/dividend-adjusted")
        assert fmp_usage.local_cap_refusal("quote") is None  # only EOD bars are capped
        self._label(monkeypatch, "daemon")
        assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None  # another label
        self._label(monkeypatch, "script:leaky")
        meter.set("2026-12-06T00:00:01-05:00")  # next ET day
        assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None

    def test_one_alert_per_label_per_et_day(self, meter, monkeypatch, alerts):
        self._label(monkeypatch, "script:leaky")
        _row(meter.now - 60, 600 * MB, path="historical-price-eod/full", label="script:leaky")
        for _ in range(3):
            assert fmp_usage.local_cap_refusal("historical-price-eod/full")
        assert [a[0] for a in alerts] == ["fmp_local_cap:script:leaky"]

    def test_bytes_inside_a_job_do_not_count(self, meter, monkeypatch):
        self._label(monkeypatch, "daemon")
        _row(meter.now - 60, 900 * MB, path="historical-price-eod/full", label="daemon", job_id="J")
        assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None

    def test_beta_window_and_whole_span_rebackfill_are_never_refused(self, meter, monkeypatch):
        """The cap is per day, not per request: an 806-day beta window (~113 KB)
        and a whole-span re-backfill (~0.66 MB) pass under a normal day."""
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        self._label(monkeypatch, "daemon")
        _row(meter.now - 60, 5 * MB, path="historical-price-eod/dividend-adjusted", label="daemon")
        for size in (806 * 140, 660_000):
            resp = MagicMock(status_code=200, content=b"x" * size, headers={})
            resp.json.return_value = [{"date": "2026-12-04", "close": 1.0}]
            with patch("data.fmp_client.requests.get", return_value=resp):
                fmp_client.historical_eod("SPY", variant="dividend-adjusted", from_date="2024-09-20",
                                          to_date="2026-12-05")

    def test_client_raises_local_cap_which_is_not_an_outage(self, meter, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        self._label(monkeypatch, "daemon")
        _row(meter.now - 60, 501 * MB, path="historical-price-eod/full", label="daemon")
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(fmp_client.FMPRequestSkipped) as exc:
                fmp_client.historical_eod("SPY", variant="full")
        get.assert_not_called()
        assert exc.value.cause == "local_cap"
        assert not fmp_client.is_outage(exc.value)
        for cause in ("not_admitted", "local_cap", "not_in_plan"):
            assert not fmp_client.is_outage(fmp_client.FMPRequestSkipped("x", cause))

    def test_cap_fails_open_with_one_error_line_when_the_ledger_is_unreadable(self, meter, monkeypatch, caplog):
        blocked = Path(str(fmp_usage.usage_dir()) + "_file")
        blocked.write_text("not a directory")
        monkeypatch.setattr(fmp_usage, "_root_override", blocked)
        with caplog.at_level(logging.ERROR, logger="data.fmp_usage"):
            assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None
            assert fmp_usage.local_cap_refusal("historical-price-eod/full") is None
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1 and "fail open" in errors[0].getMessage()


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------
class TestAdmission:
    def test_hours_rule_and_force(self, meter, monkeypatch):
        _ready(meter)
        meter.set("2026-12-02T10:00:00-05:00")  # Wednesday morning
        _set_started(meter.now - 10 * DAY)
        _anchor(0, "2026-12-02T09:00:00-05:00")
        job = fmp_usage.admit("t", {"A": 1 * MB}, refetch_allowance_mb=0)
        assert job.refused and "20:00-04:00 ET" in job.reason
        forced = fmp_usage.admit("t", {"A": 1 * MB}, refetch_allowance_mb=0, force=True)
        assert forced.complete and forced.forced
        forced.close()
        for when in ("2026-12-02T21:00:00-05:00", "2026-12-03T03:59:00-05:00", "2026-12-05T12:00:00-05:00"):
            meter.set(when)
            job = fmp_usage.admit("t", {"A": 1 * MB}, refetch_allowance_mb=0)
            assert job.complete, when
            job.close()

    def test_cli_force_flag_applies_to_the_process(self, meter):
        meter.set("2026-12-02T10:00:00-05:00")
        _set_started(meter.now - 10 * DAY)
        _anchor(0, "2026-12-02T09:00:00-05:00")
        fmp_usage.allow_daytime_bulk("test")
        job = fmp_usage.admit("t", {"A": 1 * MB}, refetch_allowance_mb=0)
        assert job.complete
        job.close()

    def test_largest_prefix_and_resume(self, meter):
        _ready(meter)
        est = {f"S{i}": 400 * MB for i in range(5)}
        job = fmp_usage.admit("t", est, refetch_allowance_mb=300)
        # daily 1500 MB: 300 allowance + 3 x 400 = 1500 fits; the 4th does not.
        assert job.admitted == ["S0", "S1", "S2"] and not job.complete
        assert job.reserved_bytes == 1500 * MB
        with pytest.raises(fmp_usage.NotAdmitted) as exc:
            job.require_complete()
        assert exc.value.exit_code == 75
        # Closed with nothing used: the reservation is released, a resume fits again.
        again = fmp_usage.admit("t", dict(list(est.items())[3:]), refetch_allowance_mb=300)
        assert again.complete
        again.close()

    def test_job_requests_stop_at_the_reservation(self, meter, monkeypatch):
        _ready(meter)
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        job = fmp_usage.admit("t", {"SPY": 150}, refetch_allowance_mb=0)
        resp = MagicMock(status_code=200, content=b"x" * 100, headers={})
        resp.json.return_value = [{"date": "2026-12-04"}]
        with patch("data.fmp_client.requests.get", return_value=resp):
            fmp_client.historical_eod("SPY", variant="full", job=job)
            fmp_client.historical_eod("SPY", variant="full", job=job)  # 200 >= 150 after this
            with pytest.raises(fmp_client.FMPRequestSkipped) as exc:
                fmp_client.historical_eod("SPY", variant="full", job=job)
        assert exc.value.cause == "not_admitted"
        with contextlib.closing(_conn()) as c:
            assert c.execute("SELECT COUNT(*) FROM requests WHERE job_id = ?", (job.job_id,)).fetchone()[0] == 2
        job.close()

    def test_a_killed_jobs_reservation_is_released_through_its_free_lock(self, meter):
        _ready(meter)
        job = fmp_usage.admit("t", {"A": 1400 * MB}, refetch_allowance_mb=0)
        assert job.complete
        assert fmp_usage.admit("t2", {"B": 200 * MB}, refetch_allowance_mb=0).refused  # day is full
        # Simulate the process dying: its lock goes away, the DB row stays open.
        import os

        os.close(job._lock_fd)
        job._lock_fd = None
        later = fmp_usage.admit("t2", {"B": 200 * MB}, refetch_allowance_mb=0)
        assert later.complete
        later.close()
        with contextlib.closing(_conn()) as c:
            closed = c.execute("SELECT closed, settled_bytes FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone()
        assert closed[0] is not None and closed[1] == 0

    def test_weekly_budget(self, meter):
        _ready(meter)
        _row(meter.now - 3 * DAY, 3800 * MB, job_id="old")
        job = fmp_usage.admit("t", {"A": 300 * MB}, refetch_allowance_mb=0)
        assert job.refused and "exceeds" in job.reason

    def test_shared_quota_stop(self, meter, monkeypatch):
        _ready(meter)
        monkeypatch.setattr(settings, "FMP_API_KEY", "k")
        job = fmp_usage.admit("t", {"A": 10 * MB}, refetch_allowance_mb=0)
        quota = MagicMock(status_code=429, content=b'"Limit Reach . Please upgrade your plan"', headers={},
                          text='"Limit Reach . Please upgrade your plan"')
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        with patch("data.fmp_client.requests.get", return_value=quota):
            with pytest.raises(fmp_client.FMPUnavailable):
                fmp_client.quote("AAPL")
        assert fmp_usage.quota_stop_active()
        assert "usage-limit" in job.request_refusal()
        refused = fmp_usage.admit("t2", {"B": 1 * MB}, refetch_allowance_mb=0)
        assert refused.refused and "usage-limit" in refused.reason
        meter.advance(301)
        assert not fmp_usage.quota_stop_active()
        job.close()

    def test_meter_off_admits_unmetered(self, monkeypatch, clock):
        monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", False)
        job = fmp_usage.admit("t", {"A": 10**15}, refetch_allowance_mb=0)
        assert job.complete and not job.metered and job.request_refusal() is None
        assert "NOT metered" in job.describe()

    def test_describe_prints_reservation_and_remaining_budget(self, meter):
        _ready(meter, anchor_mb=1000)
        job = fmp_usage.admit("t", {"A": 100 * MB}, refetch_allowance_mb=10)
        text = job.describe()
        assert "reserved 110.0 MB" in text and "headroom left" in text and "bulk today 110/1500 MB" in text
        job.close()

    def test_bad_estimate_raises(self, meter):
        with pytest.raises(ValueError):
            fmp_usage.admit("t", {"A": float("nan")})


def _race_worker(root, now, q, release):  # pragma: no cover - runs in a child process
    from data import fmp_usage as fu
    from settings import settings as s

    s.FMP_USAGE_METER_ENABLED = True
    s.FMP_PLAN_30D_LIMIT_MB = 20000
    s.FMP_PLAN_BOOST_MB = 0
    s.FMP_PLAN_BOOST_UNTIL = None
    s.FMP_BULK_DAILY_BUDGET_MB = 1500
    s.FMP_BULK_WEEKLY_BUDGET_MB = 4000
    fu._root_override = Path(root)
    fu._clock = lambda: now
    job = fu.admit("race", {"A": 1000 * fu.MB}, refetch_allowance_mb=0)
    q.put(len(job.admitted))
    release.wait(30)
    job.close()


def test_two_processes_race_and_one_prefix_wins(meter):
    _ready(meter)
    ctx = multiprocessing.get_context("spawn")
    q, release = ctx.Queue(), ctx.Event()
    procs = [ctx.Process(target=_race_worker, args=(str(fmp_usage.usage_dir()), meter.now, q, release))
             for _ in range(2)]
    for p in procs:
        p.start()
    try:
        results = sorted(q.get(timeout=60) for _ in procs)
    finally:
        release.set()
        for p in procs:
            p.join(30)
    assert results == [0, 1]  # 1000 + 1000 MB never both fit the 1500 MB day


# ---------------------------------------------------------------------------
# Anchor
# ---------------------------------------------------------------------------
class TestAnchor:
    def test_used_is_anchor_plus_ledger_after_it_plus_reservations(self, meter):
        _set_started(meter.now - 10 * DAY)
        _row(meter.now - 2 * DAY, 50 * MB)  # before the anchor: inside the dashboard reading
        _anchor(1000, datetime.fromtimestamp(meter.now - DAY, timezone.utc).isoformat())
        _row(meter.now - 3600, 70 * MB)
        job = fmp_usage.admit("t", {"A": 100 * MB}, refetch_allowance_mb=0)
        snap = fmp_usage.usage_snapshot()
        assert snap.used_bytes == 1000 * MB + 70 * MB + 100 * MB
        job.close()

    def test_expiry_with_a_short_ledger_refuses_jobs(self, meter):
        _set_started(meter.now - 10 * DAY)
        _anchor(1000, datetime.fromtimestamp(meter.now - 31 * DAY, timezone.utc).isoformat())
        snap = fmp_usage.usage_snapshot()
        assert snap.used_bytes is None and "expired" in snap.used_reason
        assert fmp_usage.admit("t", {"A": MB}, refetch_allowance_mb=0).refused

    def test_no_anchor_and_short_ledger_refuses_jobs(self, meter):
        _set_started(meter.now - 10 * DAY)
        job = fmp_usage.admit("t", {"A": MB}, refetch_allowance_mb=0)
        assert job.refused and "unknown" in job.reason

    def test_a_31_day_ledger_needs_no_anchor(self, meter):
        _set_started(meter.now - 32 * DAY)
        _row(meter.now - 40 * DAY, 999 * MB)  # outside the 31-day window
        _row(meter.now - DAY, 10 * MB)
        snap = fmp_usage.usage_snapshot()
        assert snap.used_bytes == 10 * MB

    def test_reanchor_reports_the_calibration_deltas(self, meter):
        _set_started(meter.now - 10 * DAY)
        _anchor(1000, datetime.fromtimestamp(meter.now - 5 * DAY, timezone.utc).isoformat())
        _row(meter.now - 2 * DAY, 300 * MB)
        out = fmp_usage.record_anchor(1350, datetime.fromtimestamp(meter.now, timezone.utc).isoformat())
        assert out["delta_dashboard_mb"] == 350 and out["delta_ledger_mb"] == 300
        assert out["anchor"]["measured_by"] == "fmp_dashboard"

    def test_rejects_a_future_or_negative_anchor(self, meter):
        with pytest.raises(ValueError):
            fmp_usage.record_anchor(-1, "2026-12-01T00:00:00-05:00")
        with pytest.raises(ValueError):
            fmp_usage.record_anchor(1, "2027-06-01T00:00:00-05:00")

    def test_naive_as_of_is_eastern(self, meter):
        out = fmp_usage.record_anchor(5, "2026-12-01T10:15")
        assert out["anchor"]["as_of"] == "2026-12-01T15:15:00+00:00"


# ---------------------------------------------------------------------------
# Plan boost
# ---------------------------------------------------------------------------
UNTIL = "2027-01-01T00:00:00-05:00"


@pytest.fixture
def boost(monkeypatch, meter):
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_MB", 20000)
    monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", datetime.fromisoformat(UNTIL))
    monkeypatch.setattr(settings, "FMP_BULK_DAILY_BUDGET_MB", 100000)
    monkeypatch.setattr(settings, "FMP_BULK_WEEKLY_BUDGET_MB", 100000)
    return meter


class TestBoost:
    def test_limit_mb_before_after_and_unset(self, boost, monkeypatch):
        assert fmp_usage.limit_mb(datetime.fromisoformat("2026-12-31T23:59:00-05:00")) == 40000
        assert fmp_usage.limit_mb(datetime.fromisoformat(UNTIL)) == 20000
        assert fmp_usage.limit_mb(datetime.fromisoformat("2027-01-15T00:00:00-05:00")) == 20000
        monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", None)
        assert fmp_usage.limit_mb(datetime.fromisoformat("2026-12-15T00:00:00-05:00")) == 20000
        monkeypatch.setattr(settings, "FMP_PLAN_BOOST_UNTIL", datetime(2027, 1, 1))  # naive = ET
        assert fmp_usage.limit_mb(datetime.fromisoformat("2026-12-31T23:59:00-05:00")) == 40000
        assert fmp_usage.limit_mb(datetime.fromisoformat("2027-01-01T00:00:01-05:00")) == 20000

    def test_projected_check_refuses_a_job_that_fits_40gb_but_not_the_base_at_until(self, boost):
        boost.set("2026-12-10T21:00:00-05:00")
        _set_started(boost.now - 9 * DAY)
        _anchor(0, "2026-12-07T20:00:00-05:00")
        _row(boost.now - 2 * DAY, 15000 * MB, job_id="earlier")  # a big December job, inside until-30d
        snap = fmp_usage.usage_snapshot()
        # Main term under 40 GB: 36000 - 15000 - 0 = 21000 MB free.
        assert snap.headroom_bytes == pytest.approx(21000 * MB)
        assert snap.projection["pre_ledger_gap_estimate_bytes"] == 0  # ledger predates until-30d
        # At 2027-01-01 the 15 GB is still in the window: 18000 - 15000 = 3000 MB.
        assert snap.headroom_boost_bytes == pytest.approx(3000 * MB)
        job = fmp_usage.admit("t", {"A": 5000 * MB}, refetch_allowance_mb=0)
        assert job.refused
        ok = fmp_usage.admit("t", {"A": 2900 * MB}, refetch_allowance_mb=0)
        assert ok.complete
        ok.close()

    def test_operator_dates_leave_the_anchor_out(self, boost):
        """FMP_PLAN_BOOST_UNTIL=2027-01-01T00:00-05:00 and the 2026-12-01T10:15-05:00
        anchor: the anchor ages out at 12-31 10:15 ET, before until, so the
        projection leaves it out."""
        boost.set("2026-12-01T21:00:00-05:00")
        _set_started(_ts("2026-12-01T10:30:00-05:00") - 2 * DAY)
        fmp_usage.record_anchor(20720, "2026-12-01T10:15-05:00", "FMP dashboard")
        snap = fmp_usage.usage_snapshot()
        assert snap.projection["anchor_included"] is False
        assert snap.projection["anchor_bytes"] == 0
        assert snap.used_bytes >= 20720 * MB  # the main term still counts it in full

    def test_anchor_included_when_it_outlives_until(self, boost):
        boost.set("2026-12-20T21:00:00-05:00")
        _set_started(boost.now - 5 * DAY)
        _anchor(1234, "2026-12-15T09:00:00-05:00")
        snap = fmp_usage.usage_snapshot()
        assert snap.projection["anchor_included"] is True
        assert snap.projection["anchor_bytes"] == 1234 * MB

    def test_pre_ledger_gap_is_filled_at_the_non_job_rate(self, boost):
        boost.set("2026-12-10T21:00:00-05:00")
        started = boost.now - 2 * DAY
        _set_started(started)
        _anchor(0, "2026-12-10T20:00:00-05:00")
        _row(boost.now - DAY, 100 * MB)  # non-job: 100 MB over 2 covered days = 50 MB/day
        snap = fmp_usage.usage_snapshot()
        cut = _ts(UNTIL) - 30 * DAY
        expected_gap = 50 * MB * (started - cut) / DAY
        assert snap.non_job_daily_bytes == pytest.approx(50 * MB)
        assert snap.projection["pre_ledger_gap_estimate_bytes"] == pytest.approx(expected_gap)
        future = 50 * MB * (_ts(UNTIL) - boost.now) / DAY
        assert snap.projected_at_until_bytes == pytest.approx(100 * MB + future + expected_gap)

    def test_after_until_only_the_base_applies(self, boost):
        boost.set("2027-01-02T21:00:00-05:00")
        _set_started(boost.now - 9 * DAY)
        _anchor(17000, "2027-01-02T20:00:00-05:00")
        snap = fmp_usage.usage_snapshot()
        assert not snap.boost_active and snap.limit_mb == 20000
        assert snap.headroom_boost_bytes is None
        assert snap.headroom_bytes == pytest.approx((18000 - 17000) * MB)
        assert fmp_usage.admit("t", {"A": 1500 * MB}, refetch_allowance_mb=0).refused
        ok = fmp_usage.admit("t", {"A": 900 * MB}, refetch_allowance_mb=0)
        assert ok.complete
        ok.close()

    def test_boost_ending_alert(self, boost, alerts):
        boost.set("2026-12-29T21:00:00-05:00")
        _set_started(boost.now - 5 * DAY)
        _anchor(0, "2026-12-29T20:00:00-05:00")
        assert "fmp_usage_boost_ending" in fmp_usage.housekeep()


# ---------------------------------------------------------------------------
# Alerts and surfaces
# ---------------------------------------------------------------------------
def test_usage_threshold_and_stale_anchor_alerts(meter, alerts):
    _set_started(meter.now - 10 * DAY)
    _anchor(16500, datetime.fromtimestamp(meter.now - 8 * DAY, timezone.utc).isoformat())
    keys = fmp_usage.housekeep()
    assert "fmp_usage_80pct" in keys and "fmp_usage_anchor_stale" in keys
    assert ("fmp_usage_80pct", "WARNING") in [(k, lvl) for k, lvl, _ in alerts]


def test_cli_anchor_and_status(meter, capsys):
    _set_started(meter.now - 10 * DAY)
    assert fmp_usage.main(["anchor", "--mb", "20720", "--as-of", "2026-12-05T10:15-05:00",
                           "--note", "FMP dashboard"]) == 0
    assert fmp_usage.main([]) == 0
    out = capsys.readouterr().out
    assert "Anchor: 20720 MB" in out and "UPPER BOUND" in out and "base 20000 MB" in out
    assert fmp_usage.main(["--json"]) == 0
    assert fmp_usage.main(["anchor", "--mb", "-3", "--as-of", "2026-12-05T10:15"]) == 2


def test_usage_report_unknown_when_meter_off(monkeypatch):
    monkeypatch.setattr(settings, "FMP_USAGE_METER_ENABLED", False)
    assert fmp_usage.usage_report()["status"] == "unknown"


def test_nothing_is_written_under_the_real_local_data_root(meter):
    fmp_usage.record("quote", nbytes=1)
    real = Path(settings.LOCAL_DATA_ROOT) / "fmp_usage"
    assert fmp_usage.ledger_path().parent != real


class TestRateCoverage:
    """Under one day, the non-job rate is measured over the daemon's active
    hours only (04:00-20:00 ET weekdays, at least 6) and scaled to 16 a day."""

    def test_active_hours_skip_nights_and_weekends(self):
        a = _ts("2026-12-01T18:00:00-05:00")  # Tue
        assert fmp_usage._active_hours(a, _ts("2026-12-02T06:00:00-05:00")) == pytest.approx(4.0)
        sat = _ts("2026-12-05T08:00:00-05:00")
        assert fmp_usage._active_hours(sat, sat + 10 * 3600) == 0.0

    def test_short_or_night_ledger_refuses_then_admits_after_six_active_hours(self, meter):
        meter.set("2026-12-01T20:30:00-05:00")  # Tue evening: inside bulk hours
        _ready(meter, anchor_mb=1000.0, started_days_ago=0.2)  # ~4.8 h, 4.3 of them active
        job = fmp_usage.admit("cov", [("AAA", 1 * MB)])
        assert job.refused and "non-job rate unknown" in (job.reason or "")
        _set_started(_ts("2026-12-01T10:00:00-05:00"))  # 10 active hours
        _row(_ts("2026-12-01T12:00:00-05:00"), 30 * MB)
        job = fmp_usage.admit("cov", [("AAA", 1 * MB)])
        try:
            assert job.complete
            # 30 MB over 10 active hours, scaled to 16 a day = 48 MB/day (an estimate)
            assert fmp_usage.usage_snapshot().non_job_daily_bytes == pytest.approx(48 * MB)
        finally:
            job.close()


class TestReviewFixes:
    """Batch review 2026-12-01."""

    def test_weekly_reanchor_in_december_does_not_refuse_every_job(self, boost):
        boost.set("2026-12-08T21:00:00-05:00")
        _set_started(_ts("2026-12-01T10:00:00-05:00"))  # the ledger predates until - 30d
        fmp_usage.record_anchor(25000, "2026-12-08T10:00-05:00", "FMP dashboard, weekly")
        snap = fmp_usage.usage_snapshot()
        assert snap.projection["anchor_included"] is False
        job = fmp_usage.admit("t", {"A": 500 * MB}, refetch_allowance_mb=0)
        try:
            assert job.complete
        finally:
            job.close()

    def test_close_books_bytes_of_dropped_ledger_rows(self, meter):
        _ready(meter, anchor_mb=0.0)
        job = fmp_usage.admit("t", {"A": 50 * MB}, refetch_allowance_mb=0)
        assert job.complete
        _row(meter.now, 10 * MB, job_id=job.job_id, path="historical-price-eod/dividend-adjusted")
        job._add(10 * MB)
        job._add(5 * MB)  # this row's ledger write was dropped
        job.close()
        with contextlib.closing(_conn()) as c:
            total = c.execute("SELECT SUM(bytes) FROM requests WHERE job_id = ?", (job.job_id,)).fetchone()[0]
            kinds = {r[0] for r in c.execute("SELECT kind FROM requests WHERE job_id = ?", (job.job_id,))}
        assert total == 15 * MB and "reconcile" in kinds

    def test_job_requests_fail_closed_when_the_quota_state_is_unreadable(self, meter, monkeypatch):
        _ready(meter, anchor_mb=0.0)
        job = fmp_usage.admit("t", {"A": 50 * MB}, refetch_allowance_mb=0)
        try:
            assert job.request_refusal() is None

            def boom(*a, **k):
                raise sqlite3.OperationalError("database is locked")

            with monkeypatch.context() as m:
                m.setattr(fmp_usage, "_connect", boom)
                assert "could not be read" in (job.request_refusal() or "")
                assert fmp_usage.quota_stop_active() is False  # the non-job path still fails open
        finally:
            job.close()
