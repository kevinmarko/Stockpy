"""F1's live volatility shadow (``validation/lab_vol_shadow.py``) and the
scheduler's shadow stages. Synthetic bars only, no network."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import db_config
from data import eod_bar_store as ebs
from scripts import lab_forecast_replay as rp
from scripts import lab_scheduler as ls
from settings import settings
from tests._eod_bar_store_fakes import et, install_fake_usage, install_fake_vendor, make_bars, pin_clock, sessions
from tests._lab_fit_reuse import reuse_identical_fits
from validation import lab_forecast as lf
from validation import lab_vol_shadow as vs

# One worker for the file, so the fits one test made are there for the next.
pytestmark = pytest.mark.xdist_group("lab_vol_shadow")
NAMES = ["AAA", "BBB", "CCC"]
FIRST, LAST = "2004-01-01", "2027-02-26"
CAL = sessions(FIRST, LAST)
GRID = [d for d in rp.origin_grid(CAL, "2015-03-01", 5) if d >= pd.Timestamp("2027-01-01")]


def night(day: pd.Timestamp) -> datetime:
    """02:30 ET on the calendar day after ``day`` (the pass that pins ``day``)."""
    d = day.date() + timedelta(days=1)
    return datetime(d.year, d.month, d.day, 7, 30, tzinfo=timezone.utc)


def symbol_bars(seed: int = 3, start: str = "2012-01-03", end: str = "2016-12-30") -> rp.SymbolBars:
    frame = make_bars(start, end, seed=seed)
    closes = frame["Close"].to_numpy(dtype=float)
    return rp.SymbolBars(closes, closes, pd.DatetimeIndex(frame.index))


@pytest.fixture(autouse=True)
def _night_is_the_clock(monkeypatch):
    """The stage takes max(real clock, scheduler.now_utc). Pin the real side to the
    past so the night under test decides, on whatever date the suite runs."""
    class _Past(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2000, 1, 1, tzinfo=tz)

    monkeypatch.setattr(vs, "datetime", _Past)


# -- the numbers --------------------------------------------------------------

def test_a_past_origin_equals_the_replays_numbers():
    bars = symbol_bars()
    cal = bars.dates
    start = rp.warmup_position(bars, [2015, 2016], rp.ReplayConfig())
    grid = rp.origin_grid(cal, "2015-03-01", lf.F1_HORIZON, lf.BLEND_LOOKBACK)
    pos = rp.positions(bars, grid, cal, lf.F1_HORIZON, start)
    table = lf.f1_symbol(bars.closes, bars.dates, pos, lf.F1_HORIZON,
                         lf.gjr_origin_path(bars.closes, bars.dates, pos)).set_index("date")
    for day in table.index[[0, 40, -1]]:
        got = vs.forecasts_at(bars, cal, day)
        for model in lf.F1_MODELS:
            assert got[model] == pytest.approx(table.loc[day, model], rel=1e-12, abs=0), (day, model)


def test_bars_after_the_origin_change_nothing():
    bars = symbol_bars()
    t = 900
    day = bars.dates[t]
    base = vs.forecasts_at(bars, bars.dates, day)
    moved = bars.closes.copy()
    moved[t + 1:] *= np.exp(np.random.default_rng(1).normal(0, 0.2, moved.size - t - 1))
    assert vs.forecasts_at(rp.SymbolBars(moved, moved, bars.dates), bars.dates, day) == base
    cut = rp.SymbolBars(bars.closes[: t + 1], bars.raw[: t + 1], bars.dates[: t + 1])
    assert vs.forecasts_at(cut, cut.dates, day) == base
    past = bars.closes.copy()
    past[t] *= 1.05
    assert vs.forecasts_at(rp.SymbolBars(past, past, bars.dates), bars.dates, day) != base


def test_short_history_gives_no_forecast():
    bars = symbol_bars()
    assert vs.forecasts_at(bars, bars.dates, bars.dates[lf.MIN_HISTORY - 1]) is None


# -- the stage ----------------------------------------------------------------

@pytest.fixture
def world(tmp_path, monkeypatch):
    reuse_identical_fits(monkeypatch)
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", tmp_path / "root")
    vendor = install_fake_vendor(monkeypatch)
    install_fake_usage(monkeypatch)
    pin_clock(monkeypatch, et(2027, 3, 1, 20, 0))
    exclusions = tmp_path / "exclude.txt"
    exclusions.write_text("ZZZ\n", encoding="utf-8")

    class World:
        def seed(self, names=("SPY", *NAMES), end=LAST, drop=None):
            for name in names:
                frame = make_bars(FIRST, LAST, seed=sum(map(ord, name)))
                if drop and name in drop:
                    frame = frame.drop(drop[name])
                for variant in (ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT):
                    vendor.set(variant, name, frame)
            m = ebs.get_store().run_job("seed", list(names), [ebs.RETURNS_VARIANT, ebs.UNIVERSE_VARIANT],
                                        FIRST, end)
            assert m.complete, m.incomplete

        def offline(self):
            """After seeding, any FMP job or request fails the test."""
            def boom(*a, **k):
                raise AssertionError("the shadow must never call FMP")

            monkeypatch.setattr(ebs, "_admit_job", boom)
            monkeypatch.setattr(ebs, "_fetch_eod_rows", boom)

        def refuse(self):
            """FMP admission refused (budget or bulk hours), as the live gate does."""
            def refused(*a, **k):
                raise ebs.AdmissionRefused("budget")

            monkeypatch.setattr(ebs, "_admit_job", refused)
            monkeypatch.setattr(ebs, "_fetch_eod_rows", lambda *a, **k: pytest.fail("fetched after a refusal"))

        def scheduler(self, now, **kw):
            return ls.Scheduler(output_dir=tmp_path / "out", cache_dir=tmp_path / "cache", now_utc=now,
                                candidates_reader=lambda: list(NAMES), exclude_file=exclusions,
                                revision=lambda: "rev1", **kw)

        @property
        def db(self) -> Path:
            return tmp_path / "root" / "lab_forecast_shadow.db"

        def rows(self, sql="SELECT symbol, origin, horizon, model, forecast, written_at, realized, "
                           "forecast_recheck FROM vol_forecasts ORDER BY 1, 2, 4"):
            with closing(sqlite3.connect(self.db)) as conn, conn:
                return conn.execute(sql).fetchall()

    return World()


def test_a_grid_night_writes_four_rows_a_name_once_without_fmp(world):
    world.seed()
    world.offline()
    d = GRID[0]
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["shadow_recorded"] and events[0].push is False
    rows = world.rows()
    assert [(r[0], r[3]) for r in rows] == sorted((s, m) for s in NAMES for m in lf.F1_MODELS)
    assert {r[1] for r in rows} == {d.date().isoformat()} and {r[2] for r in rows} == {5}
    assert all(r[4] > 0 and r[6] is None for r in rows)
    meta = world.rows("SELECT DISTINCT bars_end, code_rev, LENGTH(manifest_sha) FROM vol_forecasts")
    assert meta == [(d.date().isoformat(), "rev1", 64)]
    vs.scheduler_stage(world.scheduler(night(d) + timedelta(hours=1)))
    assert world.rows() == rows  # write-once


def test_outcomes_fill_later_and_a_missing_session_stays_null(world):
    d, later = GRID[0], GRID[1]
    hole = CAL[CAL.get_loc(d) + 2]
    world.seed(drop={"CCC": [hole]})
    world.offline()
    vs.scheduler_stage(world.scheduler(night(d)))
    off_grid = CAL[CAL.get_loc(d) + 3]
    assert vs.scheduler_stage(world.scheduler(night(off_grid))) == []
    assert all(r[6] is None for r in world.rows())
    events = vs.scheduler_stage(world.scheduler(night(later)))
    assert [e.kind for e in events] == ["shadow_recorded", "shadow_outcomes"]
    old = [r for r in world.rows() if r[1] == d.date().isoformat()]
    closes = make_bars(FIRST, LAST, seed=sum(map(ord, "AAA")))["Close"]
    i = closes.index.get_loc(d)
    want = float(np.sum(np.diff(np.log(closes.iloc[i:i + 6].to_numpy())) ** 2))
    for symbol, _, _, _, forecast, _, realized, recheck in old:
        if symbol == "CCC":
            assert realized is None and recheck is None
        else:
            assert recheck == pytest.approx(forecast, rel=1e-12)
            if symbol == "AAA":
                assert realized == pytest.approx(want, rel=1e-12)
    before = world.rows()
    vs.scheduler_stage(world.scheduler(night(later) + timedelta(hours=1)))
    assert world.rows() == before

    with closing(sqlite3.connect(world.db)) as conn, conn:
        counts = vs.progress(conn)
    assert counts == {"rows": 24, "origin_days": 2, "symbols": 3, "matured_rows": 8, "pending_rows": 16,
                      "matured_origin_days": 1, "max_windows_per_symbol": 1, "symbols_at_target": 0,
                      "target_windows": 60}


def test_no_row_once_the_next_session_has_opened(world):
    world.seed()
    d = GRID[0]
    nxt = CAL[CAL.get_loc(d) + 1].date()
    late = datetime(nxt.year, nxt.month, nxt.day, 14, 30, tzinfo=timezone.utc)  # 09:30 ET
    events = vs.scheduler_stage(world.scheduler(night(d)), clock=lambda: late)
    assert [e.kind for e in events] == ["waiting"]
    assert world.rows() == []
    # the pass that started too late for d pins a later day, so d is never backfilled
    vs.scheduler_stage(world.scheduler(night(CAL[CAL.get_loc(d) + 1])))
    assert world.rows() == []


def test_a_pass_that_crosses_the_open_stops_writing(world):
    world.seed()
    d = GRID[0]
    early = night(d)
    calls = []

    def clock():
        calls.append(1)  # night check, writer check, then the write itself
        return early if len(calls) <= 2 else early + timedelta(days=10)

    events = [e for e in vs.scheduler_stage(world.scheduler(early), clock=clock) if e.kind == "shadow_recorded"]
    assert "stopped at the next session's open" in events[-1].detail
    assert world.rows() == []


def test_before_the_start_date_and_on_a_dry_run_nothing_is_touched(world):
    last_2026 = CAL[CAL < pd.Timestamp("2027-01-01")][-1]
    assert vs.scheduler_stage(world.scheduler(night(last_2026))) == []
    assert vs.scheduler_stage(world.scheduler(night(GRID[0]), dry_run=True)) == []
    assert not world.db.exists()


def test_an_origin_night_tops_up_its_own_universe(world):
    d = GRID[0]
    world.seed(end=CAL[CAL.get_loc(d) - 3].date().isoformat())
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["shadow_recorded"]
    assert len(world.rows()) == len(NAMES) * len(lf.F1_MODELS)


def test_bars_that_stop_short_write_nothing(world):
    d = GRID[0]
    world.seed(names=("SPY",))
    world.seed(names=NAMES, end=CAL[CAL.get_loc(d) - 1].date().isoformat())
    world.refuse()
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["waiting"] and "have no bar on" in events[0].detail
    assert world.rows() == []


def test_the_early_half_does_all_the_fmp_work(world):
    d = GRID[0]
    world.seed(end=CAL[CAL.get_loc(d) - 3].date().isoformat())
    assert vs.prepare(world.scheduler(night(d))) == [] and world.rows() == []
    world.refuse()  # the pass is now past 04:00 ET
    assert [e.kind for e in vs.scheduler_stage(world.scheduler(night(d)))] == ["shadow_recorded"]
    assert len(world.rows()) == len(NAMES) * len(lf.F1_MODELS)


def test_a_refused_job_is_a_quiet_night_in_both_halves(world, tmp_path):
    d = GRID[0]
    world.seed(names=("SPY",))
    world.seed(names=NAMES, end="2026-11-30")  # last December is not in the store
    world.refuse()
    sched = world.scheduler(night(d))
    sched.run_shadow_stages(ls.SHADOWS_EARLY[1:] + ls.SHADOWS_LATE)
    assert [(e.kind, e.push) for e in sched.events] == [("waiting", False)]


def test_a_day_the_vendor_has_not_published_is_stale_but_a_dead_name_is_not(world):
    d = GRID[1]
    i = CAL.get_loc(d)
    world.seed(drop={"AAA": [d]})  # answered through d, but with no bar on it
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["waiting"] and world.rows() == []
    assert "1 of 3 universe names have no bar on" in events[0].detail

    world.seed(names=("AAA",), drop={"AAA": CAL[i - 8:]})  # stopped trading before the window
    with ebs.get_store()._conn() as conn:
        conn.execute("DELETE FROM eod_bars WHERE symbol = 'AAA' AND date >= ?", (CAL[i - 8].date().isoformat(),))
        conn.execute("UPDATE eod_coverage SET last_bar = ? WHERE symbol = 'AAA'", (CAL[i - 9].date().isoformat(),))
        conn.commit()
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert "1 no longer trading" in events[0].detail
    assert {r[0] for r in world.rows()} == {"BBB", "CCC"}


def test_the_universe_bars_are_asked_for_only_while_they_are_missing(world, monkeypatch):
    world.seed()
    jobs = []
    real = vs._top_up
    monkeypatch.setattr(vs, "_top_up", lambda name, *a: jobs.append(name) or real(name, *a))
    vs.scheduler_stage(world.scheduler(night(GRID[0])))
    assert jobs == ["calendar", "bars"]


def test_a_store_behind_the_pinned_end_says_so(world):
    d = GRID[0]
    world.seed(end=CAL[CAL.get_loc(d) - 1].date().isoformat())
    world.refuse()
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["waiting"] and "bars end" in events[0].detail
    assert world.rows() == []


def test_progress_on_an_empty_database(tmp_path):
    with closing(sqlite3.connect(tmp_path / "x.db")) as conn, conn:
        counts = vs.progress(conn)
    assert counts["rows"] == 0 and counts["target_windows"] == 60


# -- the database and the scheduler hook ----------------------------------------

def test_the_resolver_uses_the_redirected_data_root_and_refuses_the_main_db(tmp_path, monkeypatch):
    url, reason = db_config.resolve_lab_forecast_shadow_database_url()
    assert reason is None
    path = Path(db_config.sqlite_file_path(url))
    assert path.name == "lab_forecast_shadow.db"
    assert Path.home() / ".stockpy_local" not in path.parents
    assert db_config.resolve_lab_forecast_shadow_database_url(url)[0] is None
    monkeypatch.setattr(settings, "PAPER_LAB_DATABASE_URL", url)
    assert db_config.resolve_lab_forecast_shadow_database_url()[0] is None


def test_one_failing_shadow_is_an_error_event_and_the_other_still_runs(tmp_path, monkeypatch):
    import forecasting.forecast_band_shadow as f2

    def boom(scheduler):
        raise ValueError("broken")

    monkeypatch.setattr(f2, "scheduler_stage", boom)
    monkeypatch.setattr(vs, "scheduler_stage", lambda s: [ls.Event("f1", "shadow_recorded", "ok", push=False)])
    sched = ls.Scheduler(output_dir=tmp_path, cache_dir=tmp_path, now_utc=night(GRID[0]))
    sched.run_shadow_stages(ls.SHADOWS_EARLY[:1] + ls.SHADOWS_LATE)
    assert [(e.study, e.kind) for e in sched.events] == [("forecast_band_shadow", "error"), ("f1", "shadow_recorded")]


def test_a_night_replayed_after_the_next_open_writes_nothing(world, monkeypatch):
    """The real clock wins over the night's own time: no forecast for a day already seen."""
    d = GRID[0]
    world.seed()
    late = vs._deadline(d.date()).astimezone(timezone.utc) + timedelta(minutes=1)

    class _Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return late.astimezone(tz)

    monkeypatch.setattr(vs, "datetime", _Late)
    events = vs.scheduler_stage(world.scheduler(night(d)))
    assert [e.kind for e in events] == ["waiting"] and "next session has opened" in events[0].detail
    assert world.rows() == []
