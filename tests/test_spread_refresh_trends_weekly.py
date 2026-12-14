"""Google Trends: about weekly per term, spread evenly (spread-refresh PR, 2026-12-01).

Live evidence: ~233 tracked terms, 43-97 download batches a day, Google answered 429
every cycle. The operator's ask: each term about once a week, spread over the week.

Covers the 168 h default, the computed rolling-hour cap (``ceil(universe / interval) + 1``
starts per hour, counted from ``trends_download_batches`` so a restart keeps it), that the
cap also bounds rate-limited terms, a week-long hourly-wake simulation, ``0`` = old
behaviour, and fail-closed when the hourly count cannot be read.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from data.google_trends_client import plan_windows
from data.trends_store import TrendsStore
from desktop.daemon_runtime import (
    OrchestratorDaemon,
    _google_trends_due_terms,
    _google_trends_hourly_cap,
)
from settings import Settings, settings

NOW = datetime(2026, 12, 1, 12, 0)


# ── default + cap arithmetic ─────────────────────────────────────────────────

def test_default_interval_is_weekly():
    assert Settings.model_fields["GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS"].default == 168.0


def test_full_refresh_period_stays_at_least_the_weekly_interval():
    """The incremental path only helps when a term's full-download period (between half
    of GOOGLE_TRENDS_FULL_REFRESH_DAYS and all of it) is not shorter than the refresh
    interval; with a 7-day interval the 14-day default still leaves about one
    incremental refresh between full ones."""
    interval_days = Settings.model_fields["GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS"].default / 24.0
    assert Settings.model_fields["GOOGLE_TRENDS_FULL_REFRESH_DAYS"].default >= interval_days


@pytest.mark.parametrize(
    "universe, interval_hours, expected",
    [(233, 168.0, 3), (168, 168.0, 2), (169, 168.0, 3), (0, 168.0, 1), (10, 24.0, 2), (48, 1.0, 49)],
)
def test_hourly_cap_is_computed_from_the_universe_and_interval(universe, interval_hours, expected):
    assert _google_trends_hourly_cap(universe, interval_hours) == expected
    assert expected == math.ceil(universe / interval_hours) + 1


@pytest.mark.parametrize("interval", [0.0, -1.0, float("nan"), float("inf")])
def test_no_cap_without_a_positive_finite_interval(interval):
    assert _google_trends_hourly_cap(233, interval) is None


# ── pure selection ───────────────────────────────────────────────────────────

UNIVERSE = [f"T{i:03d}" for i in range(233)]


def test_never_attempted_terms_trickle_out_at_the_hourly_cap():
    cap = _google_trends_hourly_cap(len(UNIVERSE), 168.0)
    got = _google_trends_due_terms(
        UNIVERSE, {}, NOW, interval_hours=168.0, max_terms=10, hourly_cap=cap, started_last_hour=0,
    )
    assert got == UNIVERSE[:3]  # 3, not MAX_TERMS_PER_PASS=10


def test_nothing_starts_once_the_hour_is_used_up():
    assert _google_trends_due_terms(
        UNIVERSE, {}, NOW, interval_hours=168.0, max_terms=10, hourly_cap=3, started_last_hour=3,
    ) == []
    assert _google_trends_due_terms(
        UNIVERSE, {}, NOW, interval_hours=168.0, max_terms=10, hourly_cap=3, started_last_hour=2,
    ) == UNIVERSE[:1]


def test_rate_limited_terms_stay_due_at_once_but_respect_the_hourly_cap():
    last = {
        t: {"attempt": NOW - timedelta(minutes=30), "complete": None, "rate_limited": True}
        for t in UNIVERSE[:20]
    }
    got = _google_trends_due_terms(
        UNIVERSE, last, NOW, interval_hours=168.0, max_terms=10, hourly_cap=3, started_last_hour=0,
    )
    # First, but no burst of 10 or 20; and (br15-004) one slot stays for a term that is
    # not a rate-limit retry, so a long block cannot starve the rest of the universe.
    assert len(got) == 3
    assert got[:2] == UNIVERSE[:2] and got[2] not in UNIVERSE[:20]


def test_max_terms_per_pass_stays_an_upper_bound():
    assert len(_google_trends_due_terms(
        UNIVERSE, {}, NOW, interval_hours=1.0, max_terms=4, hourly_cap=50, started_last_hour=0,
    )) == 4


def test_a_week_of_hourly_wakes_covers_every_term_about_weekly():
    """Simulate hourly wakes for 21 days with the real selection rule: never more than
    the cap in any rolling hour, every term refreshed, and in steady state each term's
    gap is about a week (never a daily burst)."""
    cap = _google_trends_hourly_cap(len(UNIVERSE), 168.0)
    attempts: dict = {}
    starts: list[datetime] = []
    history: dict[str, list[datetime]] = {t: [] for t in UNIVERSE}
    for hour in range(21 * 24):
        now = NOW + timedelta(hours=hour)
        recent = sum(1 for s in starts if s > now - timedelta(hours=1))
        picked = _google_trends_due_terms(
            UNIVERSE, attempts, now, interval_hours=168.0, max_terms=10,
            hourly_cap=cap, started_last_hour=recent,
        )
        assert len(picked) <= cap
        for t in picked:
            attempts[t] = {"attempt": now, "complete": now, "rate_limited": False}
            starts.append(now)
            history[t].append(now)
    assert all(history[t] for t in UNIVERSE)
    gaps = [
        (b - a).total_seconds() / 3600.0
        for t in UNIVERSE for a, b in zip(history[t], history[t][1:])
    ]
    assert gaps and min(gaps) >= 168.0
    assert max(gaps) <= 168.0 + math.ceil(len(UNIVERSE) / cap) + 1  # cap-limited drift only
    per_day = [
        sum(1 for s in starts if NOW + timedelta(days=d) <= s < NOW + timedelta(days=d + 1))
        for d in range(7, 21)
    ]
    assert max(per_day) <= cap * 24  # never the 43-97 batches/day of the old schedule's bursts


# ── daemon: restart-safe cap, 0 restores old behaviour, fail closed ──────────

class _FetchResult:
    def __init__(self, windows):
        self.windows = list(windows or [])
        self.cut_short = False
        self.client_error = None


@pytest.fixture(autouse=True)
def _daemon_uses_fetch_windows(monkeypatch):
    """The daemon calls ``fetch_windows(..., client=build_client())``. These
    tests still drive it through ``fetch_overlapping_windows`` patches: the
    shim looks that name up at call time and wraps its list, and the client is
    a stand-in (no pytrends, no network)."""
    import data.google_trends_client as client_mod

    def fetch_windows(term, start_date, end_date, window_days=90, overlap_days=30, *, client=None):
        return _FetchResult(client_mod.fetch_overlapping_windows(
            term, start_date, end_date, window_days=window_days, overlap_days=overlap_days,
        ))

    monkeypatch.setattr(client_mod, "fetch_windows", fetch_windows)
    monkeypatch.setattr(client_mod, "build_client", lambda: object())


@pytest.fixture
def trends(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_MAX_TERMS_PER_PASS", 10)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED", False)
    monkeypatch.setattr("data.google_trends_client._consecutive_failures", 0)
    monkeypatch.setattr("data.google_trends_client._cooldown_until", 0.0)
    shared = TrendsStore()
    monkeypatch.setattr("data.trends_store.TrendsStore", lambda *a, **k: shared)
    return shared


def _fetch(term, start_date, end_date, **kw):
    planned = plan_windows(
        datetime.strptime(start_date, "%Y-%m-%d"), datetime.strptime(end_date, "%Y-%m-%d"),
        kw.get("window_days", 90), kw.get("overlap_days", 30),
    )
    out = []
    for i, (a, b) in enumerate(planned):
        idx = pd.date_range(a, b, freq="D")
        raw = 20.0 + 10.0 * np.sin(np.arange(len(idx)) / 9.0 + i)
        out.append(pd.Series(100.0 * raw / raw.max(), index=idx))
    return out


def _daemon(universe):
    d = OrchestratorDaemon()
    d._google_trends_universe = lambda: list(universe)
    return d


def test_default_settings_start_few_terms_and_a_restart_keeps_the_cap(trends):
    universe = [f"U{i:02d}" for i in range(20)]  # cap = ceil(20/168)+1 = 2
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as fetch:
        _daemon(universe).maybe_refresh_google_trends()
        first = [c.args[0] for c in fetch.call_args_list]
        # a brand-new daemon object on the same DB, a minute later: the hour is used up
        _daemon(universe).maybe_refresh_google_trends()
        second = [c.args[0] for c in fetch.call_args_list]
    assert first == ["U00", "U01"]
    assert second == first


def test_interval_zero_restores_the_uncapped_behaviour(trends, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 0.0)
    universe = [f"U{i:02d}" for i in range(20)]
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as fetch:
        _daemon(universe).maybe_refresh_google_trends()
    assert len(fetch.call_args_list) == 10  # MAX_TERMS_PER_PASS, as before


def test_unreadable_hour_count_fails_closed(trends, monkeypatch):
    monkeypatch.setattr(trends, "count_batches_since", lambda since: None)
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as fetch:
        _daemon(["AAA", "BBB"]).maybe_refresh_google_trends()
    fetch.assert_not_called()


def test_count_batches_since_counts_only_recent_batches(trends):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        _daemon(["AAA", "BBB"]).maybe_refresh_google_trends()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert trends.count_batches_since(now - timedelta(hours=1)) == 2
    assert trends.count_batches_since(now + timedelta(hours=1)) == 0


# ── batch review 15 ──────────────────────────────────────────────────────────

def test_br15_004_rate_limited_retries_cannot_take_every_slot():
    """While Google keeps blocking, rate-limited terms stay due at once. Before the fix
    they took every slot of every pass, so the never-attempted terms never got a turn."""
    universe = [f"T{i:02d}" for i in range(12)]
    last: dict = {}
    attempted: set = set()
    for hour in range(12):
        now = NOW + timedelta(hours=hour)
        due = _google_trends_due_terms(
            universe, last, now, interval_hours=168.0, max_terms=10, hourly_cap=3,
        )
        for t in due:  # Google blocks everything: each attempt is rate-limited
            last[t] = {"attempt": now, "complete": None, "rate_limited": True}
            attempted.add(t)
    assert attempted == set(universe)
    # Only rate-limited terms due, or a 1-slot pass: unchanged.
    only_limited = {t: {"attempt": NOW, "complete": None, "rate_limited": True} for t in universe[:3]}
    assert _google_trends_due_terms(universe[:3], only_limited, NOW, interval_hours=168.0, max_terms=10) == universe[:3]
    assert _google_trends_due_terms(universe, only_limited, NOW, interval_hours=168.0, max_terms=1) == universe[:1]


def test_br15_005_previous_wake_a_little_under_an_hour_ago_does_not_skip_the_pass(trends, monkeypatch):
    """Wakes come about an hour apart and can land seconds short of it. The window that
    counts this hour's starts is 55 minutes, so the previous pass's batches are not
    counted against this one."""
    seen: list = []

    def _count(since):
        seen.append(since)
        return 0

    monkeypatch.setattr(trends, "count_batches_since", _count)
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        _daemon(["AAA"]).maybe_refresh_google_trends()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert seen and timedelta(minutes=54) <= now - seen[0] <= timedelta(minutes=56)
