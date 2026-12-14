"""Google Trends incremental refresh (GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED).

A routine refresh downloads only the newest window (1 request) and splices it
onto the stored series; a full 6-window download still runs every
GOOGLE_TRENDS_FULL_REFRESH_DAYS. Plan:
``.claude/google_trends_incremental_refresh_implementation_plan.md``.

Covers the splice (``GoogleTrendsStitcher.splice_newest_window``), the
full-or-incremental rule (``_google_trends_refresh_kind``), the store's batch
kind and prune rule, the daemon end to end against a real in-memory store, the
Search Attention view, and a 109-term capacity simulation.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from data.google_trends_client import plan_windows
from data.trends_stitcher import ASVICalculator, GoogleTrendsStitcher
from data.trends_store import (
    BATCH_COMPLETE,
    BATCH_FAILED,
    BATCH_KIND_FULL,
    BATCH_KIND_INCREMENTAL,
    INCREMENTAL_BATCH_PREFIX,
    TrendsDownloadBatch,
    TrendsStore,
    batch_kind,
    batch_window_id,
    new_batch_id,
)
from data.trends_view import build_svi_view
from desktop.daemon_runtime import (
    INCREMENTAL_SPLICE_FAILED,
    OrchestratorDaemon,
    _google_trends_due_terms,
    _google_trends_full_refresh_period,
    _google_trends_refresh_kind,
)
from settings import settings


# ── Helpers ───────────────────────────────────────────────────────────────


def _series(start, days, *, phase=0.0, scale=100.0):
    idx = pd.date_range(start, periods=days, freq="D")
    raw = 20.0 + 10.0 * np.sin(np.arange(days) / 9.0 + phase)
    return pd.Series(scale * raw / raw.max(), index=idx)


def _windows(start_date, end_date, window_days=90, overlap_days=30, **_):
    """One series per planned window, each normalized to its own max of 100,
    like Google's."""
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


def _fetch(term, start_date, end_date, **kw):
    return _windows(start_date, end_date, **kw)


def _daemon(universe):
    d = OrchestratorDaemon()
    d._google_trends_universe = lambda: list(universe)
    return d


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
def trends_settings(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", True)
    # 0 h: every term is due on every pass, so a test can run pass after pass.
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS", 0.0)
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
    return shared


def _age_full_batches(store, term, days):
    """Move a term's full batches ``days`` into the past."""
    with store.engine.begin() as conn:
        rows = conn.execute(
            TrendsDownloadBatch.__table__.select().where(
                TrendsDownloadBatch.query_term == term
            )
        ).fetchall()
        for r in rows:
            if batch_kind(r.batch_id) == BATCH_KIND_FULL:
                conn.execute(
                    TrendsDownloadBatch.__table__.update()
                    .where(TrendsDownloadBatch.batch_id == r.batch_id)
                    .values(
                        started_at=r.started_at - timedelta(days=days),
                        finished_at=(r.finished_at or r.started_at) - timedelta(days=days),
                    )
                )


def _start_dates(fetch_mock):
    return [c.args[1] for c in fetch_mock.call_args_list]


TODAY = datetime.now(timezone.utc).replace(tzinfo=None)
FULL_START = (datetime.strptime(TODAY.strftime("%Y-%m-%d"), "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
INC_START = (datetime.strptime(TODAY.strftime("%Y-%m-%d"), "%Y-%m-%d") - timedelta(days=90)).strftime("%Y-%m-%d")


# ── Splice ────────────────────────────────────────────────────────────────


def test_splice_keeps_history_before_the_window_and_scales_the_window():
    stored = _series("2026-01-01", 365, scale=60.0)
    window = _series("2026-10-03", 91, phase=1.3)  # own scale, max 100
    spliced, meta = GoogleTrendsStitcher.splice_newest_window(stored, window, min_overlap_days=30)

    head = stored[stored.index < window.index[0]]
    pd.testing.assert_series_equal(spliced[spliced.index < window.index[0]], head, check_names=False)
    f = GoogleTrendsStitcher.get_scaling_metadata(stored, window)["f"]
    assert meta["f"] == pytest.approx(f)
    pd.testing.assert_series_equal(
        spliced[spliced.index >= window.index[0]], window * f, check_names=False, check_freq=False,
    )
    assert spliced.index[-1] == window.index[-1]
    assert meta["overlap_days"] == len(stored.index.intersection(window.index))
    assert meta["window_start"] == "2026-10-03"


def test_splice_history_does_not_depend_on_the_new_window():
    """Perturb the new window: days before it must stay bit-identical."""
    stored = _series("2026-01-01", 365)
    w1 = _series("2026-10-03", 91, phase=0.5)
    w2 = w1 * 3.7 + 11.0
    a, _ = GoogleTrendsStitcher.splice_newest_window(stored, w1, min_overlap_days=30)
    b, _ = GoogleTrendsStitcher.splice_newest_window(stored, w2, min_overlap_days=30)
    cut = w1.index[0]
    pd.testing.assert_series_equal(a[a.index < cut], b[b.index < cut])


def test_latest_asvi_after_a_splice_equals_the_window_alone():
    """ASVI cancels the splice factor: today and its 84-day baseline are all
    inside the 90-day window, on one scale."""
    stored = _series("2026-01-01", 365, scale=40.0)
    window = _series("2026-10-03", 91, phase=2.0)
    spliced, meta = GoogleTrendsStitcher.splice_newest_window(stored, window, min_overlap_days=30)
    assert abs(meta["f"] - 1.0) > 0.05  # a real rescale happened
    via_splice = ASVICalculator.compute_asvi(spliced).dropna().iloc[-1]
    window_alone = ASVICalculator.compute_asvi(window).dropna().iloc[-1]
    assert via_splice == pytest.approx(window_alone, abs=1e-9)


@pytest.mark.parametrize(
    "stored, window, match",
    [
        (pd.Series(dtype=float), _series("2026-10-03", 91), "no stored series"),
        (_series("2026-01-01", 365), pd.Series(dtype=float), "empty"),
        (_series("2026-01-01", 290), _series("2026-10-03", 91), "overlapping"),
    ],
)
def test_splice_refuses_what_it_cannot_scale(stored, window, match):
    with pytest.raises(ValueError, match=match):
        GoogleTrendsStitcher.splice_newest_window(stored, window, min_overlap_days=30)


def test_splice_refuses_a_zero_volume_overlap_instead_of_passing_through():
    stored = _series("2026-01-01", 365)
    window = _series("2026-10-03", 91)
    stored.loc[window.index[0]:] = 0.0
    with pytest.raises(ValueError, match="no search volume"):
        GoogleTrendsStitcher.splice_newest_window(stored, window, min_overlap_days=30)


# ── Full or incremental ───────────────────────────────────────────────────


NOW = datetime(2026, 12, 10, 12, 0)


def _kind(**kw):
    base = dict(
        term="AAL",
        enabled=True,
        last_full_complete=NOW - timedelta(days=3),
        stored_last_date=date(2026, 12, 9),
        latest_reason=None,
        now=NOW,
        full_refresh_days=14,
        window_days=90,
        min_overlap_days=30,
    )
    base.update(kw)
    return _google_trends_refresh_kind(**base)


def test_refresh_kind_rules():
    assert _kind() == "incremental"
    assert _kind(enabled=False) == "full"
    assert _kind(last_full_complete=None) == "full"
    assert _kind(stored_last_date=None) == "full"
    period = _google_trends_full_refresh_period("AAL", 14)
    assert _kind(last_full_complete=NOW - period) == "full"
    assert _kind(last_full_complete=NOW - period + timedelta(minutes=1)) == "incremental"
    # The newest window starts 2026-09-11; the stored series must reach 30
    # days into it (2026-10-10).
    assert _kind(stored_last_date=date(2026, 10, 10)) == "incremental"
    assert _kind(stored_last_date=date(2026, 10, 9)) == "full"
    assert _kind(latest_reason=f"{INCREMENTAL_SPLICE_FAILED}: boom") == "full"
    assert _kind(latest_reason="rate-limit cooldown") == "incremental"


def test_full_refresh_period_is_per_term_stable_and_within_half_to_full():
    periods = {t: _google_trends_full_refresh_period(t, 14) for t in [f"T{i:03d}" for i in range(200)]}
    assert all(timedelta(days=7) <= p <= timedelta(days=14) for p in periods.values())
    assert len({p.days for p in periods.values()}) >= 6  # spread across the range
    assert _google_trends_full_refresh_period("AAL", 14) == _google_trends_full_refresh_period("AAL", 14)


# ── Store ─────────────────────────────────────────────────────────────────


def test_batch_id_encodes_kind_and_legacy_ids_are_full():
    inc = new_batch_id(BATCH_KIND_INCREMENTAL)
    assert inc.startswith(INCREMENTAL_BATCH_PREFIX) and len(inc) <= 64
    assert batch_kind(inc) == BATCH_KIND_INCREMENTAL
    assert batch_kind(new_batch_id()) == BATCH_KIND_FULL
    assert batch_kind("0123456789abcdef0123456789abcdef") == BATCH_KIND_FULL
    assert batch_kind(None) == BATCH_KIND_FULL


def _record(store, term, kind, started, status=BATCH_COMPLETE, reason=None):
    bid = new_batch_id(kind)
    store.record_batch(
        batch_id=bid, query_term=term, started_at=started, finished_at=started,
        windows_expected=1, windows=[(batch_window_id(bid, date(2026, 1, 1), date(2026, 1, 2)),
                                      [{"date": date(2026, 1, 1), "value": 1.0}])],
        status=status, reason=reason,
    )
    return bid


def test_store_kind_queries():
    s = TrendsStore("sqlite:///:memory:")
    t0 = datetime(2026, 11, 1)
    full = _record(s, "AAL", BATCH_KIND_FULL, t0)
    inc1 = _record(s, "AAL", BATCH_KIND_INCREMENTAL, t0 + timedelta(days=1))
    inc2 = _record(s, "AAL", BATCH_KIND_INCREMENTAL, t0 + timedelta(days=2))
    _record(s, "AAL", BATCH_KIND_INCREMENTAL, t0 + timedelta(days=3), status=BATCH_FAILED)

    assert s.last_full_completes() == {"AAL": t0}
    assert s.latest_batch("AAL")["batch_id"] == inc2
    assert s.latest_batch("AAL")["kind"] == BATCH_KIND_INCREMENTAL
    assert s.latest_batch("AAL", kind=BATCH_KIND_FULL)["batch_id"] == full
    assert [b["batch_id"] for b in s.complete_incremental_batches_since("AAL", t0)] == [inc2, inc1]
    assert s.complete_incremental_batches_since("AAL", t0 + timedelta(days=1, hours=1))[0]["batch_id"] == inc2


def test_prune_keeps_the_full_batch_behind_many_incremental_ones():
    """Counted together, 20 daily splices would prune the only full batch.

    Every incremental newer than the newest full one is the splice history the
    viewer needs (review fix 2026-12-14), so all 20 are kept; the bound by
    ``keep`` applies to incrementals older than the newest full batch."""
    s = TrendsStore("sqlite:///:memory:")
    t0 = datetime(2026, 11, 1)
    full = _record(s, "AAL", BATCH_KIND_FULL, t0)
    incs = [_record(s, "AAL", BATCH_KIND_INCREMENTAL, t0 + timedelta(days=i + 1)) for i in range(20)]
    s.prune_raw_batches("AAL", keep=14)
    left = {r.window_id.split("/")[0] for r in s.load_raw_windows("AAL")}
    assert full in left
    assert left == {full, *incs}
    # older incrementals (before a newer full batch) still prune by keep
    full2 = _record(s, "AAL", BATCH_KIND_FULL, t0 + timedelta(days=30))
    s.prune_raw_batches("AAL", keep=14)
    left = {r.window_id.split("/")[0] for r in s.load_raw_windows("AAL")}
    assert left == {full, full2, *incs[-14:]}


# ── Daemon end to end ─────────────────────────────────────────────────────


def test_flag_off_every_refresh_is_full(trends_settings, store, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED", False)
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        for _ in range(3):
            _daemon(["AAL"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [FULL_START] * 3
    batch = store.latest_batch("AAL")
    assert batch["kind"] == BATCH_KIND_FULL and batch["windows_expected"] == 6


def test_second_refresh_is_incremental_and_splices(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        _daemon(["AAL"]).maybe_refresh_google_trends()
        before = store.get_stitched_series("AAL")
        _daemon(["AAL"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [FULL_START, INC_START]

    batch = store.latest_batch("AAL")
    assert batch["kind"] == BATCH_KIND_INCREMENTAL
    assert batch["status"] == BATCH_COMPLETE
    assert batch["windows_expected"] == batch["windows_fetched"] == 1
    meta = json.loads(batch["reason"])["incremental"]
    assert meta["window_start"] == INC_START and meta["overlap_days"] >= 30

    after = store.get_stitched_series("AAL")
    cut = date.fromisoformat(INC_START)
    assert [r for r in after if r["date"] < cut] == [r for r in before if r["date"] < cut]
    assert after[-1]["date"] == before[-1]["date"]
    assert store.stitched_summary()["AAL"]["stitched_at"] == batch["finished_at"]


def test_old_full_download_forces_a_full_refresh(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        _daemon(["AAL"]).maybe_refresh_google_trends()
        _age_full_batches(store, "AAL", 14)
        _daemon(["AAL"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [FULL_START, FULL_START]


def test_failed_splice_keeps_the_series_and_asks_for_a_full_download(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        _daemon(["AAL"]).maybe_refresh_google_trends()
    before = store.get_stitched_series("AAL")

    def zero_window(term, start_date, end_date, **kw):
        return [w * 0.0 for w in _windows(start_date, end_date, **kw)]

    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=zero_window), \
         patch("data.google_trends_client.is_in_cooldown", return_value=False):
        _daemon(["AAL"]).maybe_refresh_google_trends()
    failed = store.latest_batch("AAL", complete_only=False)
    assert failed["kind"] == BATCH_KIND_INCREMENTAL and failed["status"] == BATCH_FAILED
    assert failed["reason"].startswith(INCREMENTAL_SPLICE_FAILED)
    assert store.get_stitched_series("AAL") == before

    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        _daemon(["AAL"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [FULL_START]


def test_rate_limited_incremental_retries_incrementally(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        _daemon(["AAL"]).maybe_refresh_google_trends()
    with patch("data.google_trends_client.fetch_overlapping_windows", return_value=[]), \
         patch("data.google_trends_client.is_in_cooldown", side_effect=[False, True]):
        _daemon(["AAL"]).maybe_refresh_google_trends()
    limited = store.latest_batch("AAL", complete_only=False)
    assert limited["reason"] == "rate-limit cooldown"
    assert store.last_attempts()["AAL"]["rate_limited"] is True
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        _daemon(["AAL"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [INC_START]


def test_view_draws_windows_from_the_full_batch_and_summarises_splices(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        for _ in range(3):
            _daemon(["AAL"]).maybe_refresh_google_trends()
    view = build_svi_view(store, "AAL")
    assert view["status"] == "ok"
    assert view["batch"]["batch_id"].startswith(INCREMENTAL_BATCH_PREFIX)
    assert len(view["raw_windows"]) == 6
    inc = view["incremental"]
    assert inc["splices_since_full"] == 2
    assert inc["window_start"] == INC_START and inc["earliest_window_start"] == INC_START
    assert inc["factor"] is not None and inc["overlap_days"] >= 30
    check = view["recompute_check"]
    assert check["scope"] == "before_first_splice"
    assert check["matches"] is True and check["compared_days"] > 200


def test_view_without_splices_is_unchanged(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch):
        _daemon(["AAL"]).maybe_refresh_google_trends()
    view = build_svi_view(store, "AAL")
    assert view["incremental"] is None
    assert view["recompute_check"]["scope"] == "whole_series"
    assert view["recompute_check"]["matches"] is True


# ── Capacity ──────────────────────────────────────────────────────────────


def _simulate(*, incremental: bool, terms: int = 109, days: int = 21, daily_requests: int = 216):
    """Hourly wakes against a Google that allows ``daily_requests`` a day,
    then blocks until midnight. Returns each term's longest gap between
    successful refreshes (hours) after a 7-day warm-up."""
    universe = [f"T{i:03d}" for i in range(terms)]
    attempts: dict = {}
    last_full: dict = {}
    stored_last: dict = {}
    successes: dict = {t: [] for t in universe}
    start = datetime(2026, 12, 1)
    used, day = 0, start.date()
    for h in range(days * 24):
        now = start + timedelta(hours=h)
        if now.date() != day:
            used, day = 0, now.date()
        due = _google_trends_due_terms(universe, attempts, now, interval_hours=24.0, max_terms=10)
        for term in due:
            kind = _google_trends_refresh_kind(
                term=term,
                enabled=incremental,
                last_full_complete=last_full.get(term),
                stored_last_date=stored_last.get(term),
                latest_reason=None,
                now=now,
                full_refresh_days=14,
                window_days=90,
                min_overlap_days=30,
            )
            cost = 1 if kind == "incremental" else 6
            if used + cost > daily_requests:
                attempts[term] = {"attempt": now, "complete": None, "rate_limited": True}
                used = daily_requests
                break
            used += cost
            attempts[term] = {"attempt": now, "complete": now, "rate_limited": False}
            stored_last[term] = now.date()
            if kind == "full":
                last_full[term] = now
            successes[term].append(now)
    warm = start + timedelta(days=7)
    gaps = {}
    for term, times in successes.items():
        times = [t for t in times if t >= warm]
        gaps[term] = max(((b - a).total_seconds() / 3600 for a, b in zip(times, times[1:])), default=1e9)
    return gaps


def test_capacity_incremental_refreshes_109_terms_inside_the_staleness_limit():
    gaps = _simulate(incremental=True)
    assert max(gaps.values()) < 48.0


def test_capacity_full_only_leaves_terms_past_the_staleness_limit():
    """Today's behaviour, for contrast: the 2026-11 live gaps were ~57-68 h."""
    gaps = _simulate(incremental=False)
    assert sorted(gaps.values())[len(gaps) // 2] > 48.0


def test_a_kind_choice_error_falls_back_to_a_full_download(trends_settings, store):
    with patch("data.google_trends_client.fetch_overlapping_windows", side_effect=_fetch) as f:
        _daemon(["AAL", "ABR"]).maybe_refresh_google_trends()
        with patch("desktop.daemon_runtime._google_trends_refresh_kind", side_effect=RuntimeError("boom")):
            _daemon(["AAL", "ABR"]).maybe_refresh_google_trends()
    assert _start_dates(f) == [FULL_START] * 4
    assert store.latest_batch("ABR")["kind"] == BATCH_KIND_FULL
