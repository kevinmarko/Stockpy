"""The F4 replay runner (``scripts/lab_point_skill_replay.py``): the date lock,
the four modes, resume, pinned inputs, write-once and refusals. Synthetic bars
and a fast fake engine; no model is fitted."""
from __future__ import annotations

import functools
import itertools
import json
import math
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from data import fmp_usage
from scripts import lab_point_skill_replay as rs
from validation import lab_point_skill as ps

pytestmark = pytest.mark.xdist_group("lab_point_skill_replay")

NAMES = [f"N{chr(65 + i)}" for i in range(22)]
PAYERS = NAMES[::2]
CONFIG = rs.Config(data_start="2013-01-02", data_end="2016-12-30", first_origin="2015-01-01",
                   first_year=2015, last_year=2016, size_draws=40)
CALENDAR = pd.bdate_range(CONFIG.data_start, CONFIG.data_end)


class Bars:
    """An injected bar fetch that counts its calls."""

    def __init__(self):
        self.calls = 0

    def __call__(self, symbols, start, end, variant):
        self.calls += 1
        out = {}
        for s in symbols:
            rng = np.random.default_rng(500 + sum(ord(ch) * 31 ** i for i, ch in enumerate(s)))
            days = CALENDAR[CALENDAR <= end]
            close = 100.0 * np.exp(np.cumsum(rng.standard_t(6, len(CALENDAR)) * 0.012))[: len(days)]
            out[s] = pd.DataFrame({"Close": close, "Volume": 1e6}, index=days)
        return out


def dividends(symbol, job=None):
    if symbol not in PAYERS:
        return []
    return [{"date": str(d.date()), "dividend": 0.5} for d in CALENDAR[::63]]


class Engine:
    """The methods ``forecast_origin`` calls, each a cheap function of the window."""

    def shrink_drift(self, mu, sigma, n):
        return 0.5 * mu

    def run_arima_fit(self, c):
        return c

    def forecast_from_arima_fit(self, c, h):
        return float(c[-1] * (c[-1] / c[-20]) ** 0.3)

    def run_holt_winters_fit(self, c):
        return c

    def forecast_from_hw_fit(self, fit, h, c):
        return float(c[-1] + 0.2 * (c[-50:].mean() - c[-1]))

    def run_prophet_forecast(self, series, days_forward, ticker=None, persist=True):
        v = float(series.iloc[-1] + 0.3 * (series.mean() - series.iloc[-1]))
        return v, v, v


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A runner over a fresh output folder. The statistical bars of the size check
    are opened wide: whether 40 draws meet them is not what these tests are about."""
    monkeypatch.setattr(ps, "CALIBRATION_DRAWS", 4)
    monkeypatch.setattr(ps, "SIZE_BAR_05", 1.0)
    monkeypatch.setattr(ps, "SIZE_BAR_01", 1.0)
    db = tmp_path / "candidates.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE price_bars (symbol TEXT, date TEXT)")
        conn.executemany("INSERT INTO price_bars VALUES (?, '2016-01-04')", [(s,) for s in NAMES])
    out = tmp_path / "out"
    bars = Bars()

    def run(*argv, today=rs.READ_DATE, **kwargs):
        kwargs.setdefault("fetch", bars)
        kwargs.setdefault("dividends_fetch", dividends)
        kwargs.setdefault("engine", Engine())
        return rs.main([*argv, "--db", str(db), "--output-dir", str(out)], today=today, config=CONFIG, **kwargs)

    return SimpleNamespace(run=run, out=out, bars=bars, folder=rs.Folder.of(out), frozen=rs.frozen_path(out))


def _files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# ---------------------------------------------------------------------------
# Date lock and coverage
# ---------------------------------------------------------------------------

def test_the_read_is_refused_before_its_date_and_nothing_is_loaded(lab, capsys):
    assert lab.run("--read", today=rs.READ_DATE - timedelta(days=1)) == rs.EXIT_LOCKED
    assert lab.bars.calls == 0 and not lab.out.exists()
    assert "2027-01-22" in capsys.readouterr().err


def test_the_registered_dates_are_the_defaults():
    cfg = rs.Config()
    assert rs.READ_DATE == date(2027, 1, 22)
    assert (cfg.data_start, cfg.data_end, cfg.first_origin) == ("2004-01-01", "2026-12-31", "2015-01-01")
    assert (cfg.first_year, cfg.last_year, cfg.size_draws) == (2015, 2026, 2000)


def test_coverage_only_fits_nothing_and_writes_nothing(lab, capsys):
    class NoFit:
        def __getattr__(self, name):
            raise AssertionError(f"coverage must not fit a model ({name})")

    assert lab.run("--coverage-only", today=date(2027, 1, 2), engine=NoFit()) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["names"] == len(NAMES) and got["forecasts"] > 0
    assert got["by_year"]["2015"]["origin_days"] > 0
    assert not lab.out.exists()


# ---------------------------------------------------------------------------
# The full chain
# ---------------------------------------------------------------------------

def test_forecasts_then_size_check_then_read_and_neither_result_is_rewritten(lab, capsys):
    assert lab.run("--forecasts") == 0
    assert lab.run("--size-check") == 0
    assert lab.run("--read") == 0
    report = json.loads(lab.frozen.read_text())
    assert report["study"] == "f4" and report["result"]["verdict"] in {"pass", "bounded_no", "inconclusive"}
    assert report["horizon_30"]["n_dates"] >= 0.9 * report["origin_days_scorable"] >= 24
    assert set(report["horizon_30"]["models"]) == set(ps.MODELS)

    frozen, checked, calls = lab.frozen.read_bytes(), lab.folder.size_check.read_bytes(), lab.bars.calls
    assert lab.run("--read") == 0
    assert lab.run("--size-check") == 0
    assert lab.frozen.read_bytes() == frozen and lab.folder.size_check.read_bytes() == checked
    assert lab.bars.calls == calls
    capsys.readouterr()
    # Nothing more is added once the size check has used the forecasts.
    assert lab.run("--forecasts") == rs.EXIT_FAILED
    assert "size check used" in capsys.readouterr().err


def test_no_realized_outcome_before_the_read(lab, capsys, monkeypatch):
    def scored(*a, **k):
        raise AssertionError("outcomes belong to the read")

    monkeypatch.setattr(rs, "add_outcomes", scored)
    assert lab.run("--forecasts") == 0
    assert lab.run("--size-check") == 0
    said = capsys.readouterr()
    for name in NAMES:
        columns = list(pd.read_pickle(lab.folder.forecasts(name))["rows"].columns)
        assert "sigma" in columns
        assert not [c for c in columns if c.startswith(("price_", "total_"))]
    for text in (said.out, said.err, lab.folder.size_check.read_text()):
        assert "price_" not in text and "total_" not in text
    assert not lab.frozen.exists()


def test_the_studies_folder_of_f1_and_f2_is_left_alone(lab):
    other = lab.out / "lab_studies" / "f1_f2_candidates.json"
    other.parent.mkdir(parents=True)
    other.write_text('{"candidates": ["ZZZ"]}')
    before = _files(lab.out)
    for mode in ("--forecasts", "--size-check", "--read"):
        assert lab.run(mode) == 0
    after = _files(lab.out)
    assert after["lab_studies/f1_f2_candidates.json"] == before["lab_studies/f1_f2_candidates.json"]
    new = set(after) - set(before)
    assert all(p.startswith("lab_point_skill/") or p == "lab_studies/f4_point_skill_replay.json" for p in new), new


# ---------------------------------------------------------------------------
# What the read needs
# ---------------------------------------------------------------------------

def test_no_read_without_a_size_check(lab, capsys):
    assert lab.run("--forecasts") == 0
    assert lab.run("--read") == rs.EXIT_LOCKED
    assert "--size-check first" in capsys.readouterr().err and not lab.frozen.exists()


def test_no_read_after_a_failed_size_check(lab, capsys, monkeypatch):
    monkeypatch.setattr(ps, "SIZE_BAR_05", -1.0)  # nothing can meet it
    assert lab.run("--forecasts") == 0
    assert lab.run("--size-check") == rs.EXIT_FAILED
    written = lab.folder.size_check.read_bytes()
    assert lab.run("--size-check") == rs.EXIT_FAILED  # a rerun says the same and rewrites nothing
    assert lab.folder.size_check.read_bytes() == written
    assert lab.run("--read") == rs.EXIT_LOCKED
    assert "did not pass" in capsys.readouterr().err and not lab.frozen.exists()


def test_no_read_when_a_saved_forecast_changed_after_the_size_check(lab, capsys):
    assert lab.run("--forecasts") == 0
    assert lab.run("--size-check") == 0
    path = lab.folder.forecasts(NAMES[3])
    saved = pd.read_pickle(path)
    saved["rows"].loc[0, "arima_30"] += 1e-9
    pd.to_pickle(saved, path)
    assert lab.run("--read") == rs.EXIT_LOCKED
    assert "not the ones the size check used" in capsys.readouterr().err and not lab.frozen.exists()


# ---------------------------------------------------------------------------
# Resume, pinned inputs, refusals
# ---------------------------------------------------------------------------

def _spy_on_names(monkeypatch, broken=()):
    done, real = [], rs.forecast_symbol

    # ``wraps`` keeps the model fingerprint, which reads this function's source.
    @functools.wraps(real)
    def spy(symbol, inputs, engine):
        done.append(symbol)
        if symbol in broken:
            raise RuntimeError("boom")
        return real(symbol, inputs, engine)

    monkeypatch.setattr(rs, "forecast_symbol", spy)
    return done


def test_a_stopped_run_goes_on_without_recomputing_finished_names(lab, monkeypatch):
    done = _spy_on_names(monkeypatch)
    minutes = itertools.count()
    with monkeypatch.context() as m:
        # A clock that moves one minute every time it is read.
        m.setattr(rs, "time", SimpleNamespace(monotonic=lambda: 60.0 * next(minutes)))
        assert lab.run("--forecasts", "--max-minutes", "3") == rs.EXIT_UNFINISHED
    first = list(done)
    assert 0 < len(first) < len(NAMES)
    saved = {n: lab.folder.forecasts(n).stat().st_mtime_ns for n in first}
    done.clear()
    assert lab.run("--forecasts") == 0
    assert done == sorted(set(NAMES) - set(first))
    assert {n: lab.folder.forecasts(n).stat().st_mtime_ns for n in first} == saved


def test_max_minutes_zero_exits_unfinished(lab, monkeypatch):
    minutes = itertools.count()
    with monkeypatch.context() as m:
        m.setattr(rs, "time", SimpleNamespace(monotonic=lambda: 60.0 * next(minutes)))
        assert lab.run("--forecasts", "--max-minutes", "0") == rs.EXIT_UNFINISHED
    assert not any(lab.folder.forecasts(n).exists() for n in NAMES)
    assert lab.run("--forecasts") == 0


def _failures(lab):
    return json.loads(lab.folder.failed.read_text())


def test_a_name_that_raises_does_not_stop_the_others_and_is_retried(lab, monkeypatch, capsys):
    with monkeypatch.context() as m:
        done = _spy_on_names(m, broken={NAMES[2]})
        assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
    assert done == NAMES and NAMES[2] in capsys.readouterr().err
    assert [n for n in NAMES if not lab.folder.forecasts(n).exists()] == [NAMES[2]]
    assert _failures(lab)[NAMES[2]]["tries"] == 1
    done = _spy_on_names(monkeypatch)
    assert lab.run("--forecasts") == 0
    assert done == [NAMES[2]] and _failures(lab) == {}


def test_a_name_that_failed_twice_is_left_out_when_few_enough(lab, monkeypatch):
    assert (rs.FAILED_TRIES, rs.MAX_FAILED_SHARE) == (2, 0.02)
    monkeypatch.setattr(rs, "MAX_FAILED_SHARE", 0.05)  # one of 22 names
    done = _spy_on_names(monkeypatch, broken={NAMES[2]})
    assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
    done.clear()
    assert lab.run("--forecasts") == 0
    assert done == [NAMES[2]] and _failures(lab)[NAMES[2]]["tries"] == 2
    done.clear()
    assert lab.run("--forecasts") == 0 and done == []  # no third try
    assert lab.run("--size-check") == 0
    assert json.loads(lab.folder.size_check.read_text())["missing_names"] == [NAMES[2]]


def test_too_many_failed_names_refuse(lab, monkeypatch, capsys):
    _spy_on_names(monkeypatch, broken={NAMES[2]})  # 1 of 22 is over 2%
    assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
    assert lab.run("--forecasts") == rs.EXIT_FAILED
    assert "the run is broken" in capsys.readouterr().err
    assert lab.run("--size-check") == rs.EXIT_FAILED
    assert not lab.folder.size_check.exists()


def _spoil(path, how):
    if how == "missing":
        path.unlink()
    elif how == "corrupt":
        path.write_bytes(b"not a pickle")
    else:
        pd.to_pickle({**pd.read_pickle(path), "stamp": "another:run"}, path)


@pytest.mark.parametrize("how", ["missing", "corrupt", "other stamp"])
def test_an_unusable_saved_file_blocks_the_size_check_and_is_made_again(lab, monkeypatch, how):
    monkeypatch.setattr(rs, "MAX_FAILED_SHARE", 0.5)  # not attempted is not failed: no share excuses it
    assert lab.run("--forecasts") == 0
    _spoil(lab.folder.forecasts(NAMES[5]), how)
    assert lab.run("--size-check") == rs.EXIT_UNFINISHED
    assert not lab.folder.size_check.exists()
    done = _spy_on_names(monkeypatch)
    assert lab.run("--forecasts") == 0
    assert done == [NAMES[5]]
    assert lab.run("--size-check") == 0


def test_the_size_check_waits_for_a_name_that_has_a_try_left(lab, monkeypatch):
    monkeypatch.setattr(rs, "MAX_FAILED_SHARE", 0.5)
    _spy_on_names(monkeypatch, broken={NAMES[2]})
    assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
    assert lab.run("--size-check") == rs.EXIT_UNFINISHED
    assert not lab.folder.size_check.exists()


def test_new_inputs_do_not_reuse_the_old_per_name_files(lab, monkeypatch):
    class Moved(Bars):
        def __call__(self, *args):
            out = super().__call__(*args)
            for frame in out.values():
                frame["Close"] *= 1.001
            return out

    assert lab.run("--forecasts") == 0
    lab.folder.manifest.unlink()
    done = _spy_on_names(monkeypatch)
    assert lab.run("--forecasts", fetch=Moved()) == 0
    assert done == NAMES


def test_a_silent_model_stops_the_run_before_any_name(lab, monkeypatch, capsys):
    class NoArima(Engine):
        def forecast_from_arima_fit(self, c, h):
            return float("nan")

    done = _spy_on_names(monkeypatch)
    assert lab.run("--forecasts", engine=NoArima()) == rs.EXIT_FAILED
    assert "arima" in capsys.readouterr().err
    assert done == [] and not (lab.folder.root / "forecasts").exists()


@pytest.mark.parametrize("silent, total, broken", [(3, 10, True), (2, 4, False), (3, 100, False), (21, 100, True),
                                                    (20, 100, False)])
def test_a_name_with_a_mostly_silent_model_is_a_failure(silent, total, broken):
    rows = pd.DataFrame({f"{m}_30_reason": [ps.REASON_OK] * total for m in ps.BASE_MODELS})
    rows.loc[: silent - 1, "prophet_30_reason"] = ps.REASON_NO_OUTPUT
    if broken:
        with pytest.raises(RuntimeError, match="prophet"):
            rs.check_output(rows, "AAA")
    else:
        rs.check_output(rows, "AAA")


def test_a_name_with_a_silent_model_is_not_saved(lab, monkeypatch):
    real = rs.forecast_symbol

    @functools.wraps(real)
    def silent(symbol, inputs, engine):
        rows = real(symbol, inputs, engine)
        if symbol == NAMES[4]:
            rows["holt_winters_30_reason"] = ps.REASON_NO_OUTPUT
        return rows

    monkeypatch.setattr(rs, "forecast_symbol", silent)
    assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
    assert not lab.folder.forecasts(NAMES[4]).exists()
    assert "holt_winters" in _failures(lab)[NAMES[4]]["error"]


@pytest.mark.parametrize("mode", ["--forecasts", "--size-check", "--read"])
def test_a_changed_model_fingerprint_refuses(lab, monkeypatch, capsys, mode):
    assert lab.run("--forecasts") == 0
    if mode != "--size-check":
        assert lab.run("--size-check") == 0
    if mode == "--forecasts":
        lab.folder.size_check.unlink()
    monkeypatch.setattr(rs, "model_fingerprint", lambda: "another")
    capsys.readouterr()
    assert lab.run(mode) == rs.EXIT_FAILED
    assert "changed since" in capsys.readouterr().err and not lab.frozen.exists()


def test_no_read_when_the_scoring_code_changed_after_the_size_check(lab, monkeypatch, capsys):
    assert lab.run("--forecasts") == 0
    assert lab.run("--size-check") == 0
    assert json.loads(lab.folder.size_check.read_text())["scoring_fingerprint"] == rs.scoring_fingerprint()
    monkeypatch.setattr(rs, "scoring_fingerprint", lambda: "another")
    assert lab.run("--read") == rs.EXIT_LOCKED
    assert "scoring code changed" in capsys.readouterr().err and not lab.frozen.exists()


def test_a_changed_inputs_file_refuses(lab, capsys):
    assert lab.run("--forecasts") == 0
    with open(lab.folder.inputs, "ab") as fh:
        fh.write(b"x")
    assert lab.run("--size-check") == rs.EXIT_FAILED
    assert "not the file that was pinned" in capsys.readouterr().err
    assert not lab.folder.size_check.exists()


def _not_admitted():
    return fmp_usage.NotAdmitted(SimpleNamespace(describe=lambda: "no budget"))


def test_a_refused_bar_job_exits_75_with_nothing_pinned(lab, monkeypatch):
    def refuse(*a, **k):
        raise _not_admitted()

    monkeypatch.setattr(rs.bt, "admit_bars_job", refuse)
    assert lab.run("--forecasts") == rs.EXIT_REFUSED
    assert lab.bars.calls == 0
    assert not lab.folder.manifest.exists() and not lab.folder.inputs.exists()


def test_a_refused_dividend_job_exits_75_with_nothing_pinned(lab, monkeypatch):
    real = fmp_usage.admit

    def admit(name, *a, **k):
        if "dividends" in name:
            raise _not_admitted()
        return real(name, *a, **k)

    monkeypatch.setattr(fmp_usage, "admit", admit)
    assert lab.run("--forecasts") == rs.EXIT_REFUSED
    assert lab.bars.calls > 0 and not lab.folder.manifest.exists()


def test_a_dividend_job_that_stopped_early_exits_75(lab, monkeypatch, capsys):
    real = rs.bt.load_l16_dividends

    def stopped(*args, **kwargs):
        got = real(*args, **kwargs)
        got["rows"][NAMES[1]] = None
        got["stats"]["not_requested"] = [NAMES[1]]
        return got

    monkeypatch.setattr(rs.bt, "load_l16_dividends", stopped)
    assert lab.run("--forecasts") == rs.EXIT_REFUSED
    said = capsys.readouterr().err
    assert "never asked" in said and "--release-failed" not in said
    assert not lab.folder.manifest.exists()


def test_failed_dividends_refuse_until_the_name_is_released(lab, capsys):
    def flaky(symbol, job=None):
        return None if symbol == NAMES[1] else dividends(symbol)

    assert lab.run("--forecasts", dividends_fetch=flaky) == rs.EXIT_FAILED
    assert NAMES[1] in capsys.readouterr().err and not lab.folder.manifest.exists()
    assert lab.run("--forecasts", "--release-failed", NAMES[1], dividends_fetch=flaky) == 0
    manifest = json.loads(lab.folder.manifest.read_text())
    assert manifest["released_names"] == [NAMES[1]] and manifest["names"] == len(NAMES) - 1
    assert not lab.folder.forecasts(NAMES[1]).exists()


# ---------------------------------------------------------------------------
# Outcomes, by hand
# ---------------------------------------------------------------------------

def _one_name(n=330, ex_after=15):
    """One payer and the calendar symbol; the dividend goes ex ``ex_after``
    sessions after grid day 26. The as-traded close is twice the adjusted one."""
    calendar = pd.bdate_range("2014-01-02", periods=n)
    closes = 100.0 * np.exp(np.cumsum(np.random.default_rng(4).normal(0, 0.01, n)))
    grid = calendar[10::10]
    at = calendar.get_loc(grid[26])
    adj = pd.DataFrame({"AAA": closes, "SPY": closes}, index=calendar)
    data = {"adj_close": adj, "raw_close": adj * 2.0}
    divs = {"AAA": [{"date": str(calendar[at + ex_after].date()), "dividend": 3.0}]}
    inputs = rs.Inputs({}, data, {"AAA": [2015]}, divs, calendar, grid)
    drop = math.log1p(-3.0 / (2.0 * closes[at + ex_after - 1]))
    return inputs, closes, at, drop


def test_outcomes_are_price_moves_and_total_moves_by_hand():
    inputs, closes, at, drop = _one_name()
    late = inputs.grid[-2]  # the 10-day window ends inside the data, the 30-day one does not
    rows = pd.DataFrame({"date": [inputs.calendar[at], late], "symbol": "AAA"})
    out = rs.add_outcomes(rows, inputs)
    for h in ps.HORIZONS:
        if at + h < len(closes):
            total = math.log(closes[at + h] / closes[at])
            assert out[f"total_{h}"].iloc[0] == pytest.approx(total, abs=1e-12)
            assert out[f"price_{h}"].iloc[0] == pytest.approx(total + (drop if h >= 15 else 0.0), abs=1e-12)
        else:
            assert math.isnan(out[f"price_{h}"].iloc[0]) and math.isnan(out[f"total_{h}"].iloc[0])
    assert drop < -0.001
    assert math.isfinite(out["price_10"].iloc[1])
    assert math.isnan(out["price_30"].iloc[1]) and math.isnan(out["total_30"].iloc[1])
    assert out["group"].iloc[0] == "non_payer"  # the dividend is still ahead at the origin


def test_ten_day_moves_are_price_moves_by_hand():
    inputs, closes, at, drop = _one_name(ex_after=5)
    moves = rs.ten_day_moves(inputs, ["AAA"])
    assert moves.shape == (len(inputs.grid), 1)
    assert moves[26, 0] == pytest.approx(math.log(closes[at + 10] / closes[at]) + drop, abs=1e-12)
    assert moves[25, 0] == pytest.approx(math.log(closes[at] / closes[at - 10]), abs=1e-12)
    assert math.isnan(moves[-1, 0])  # no bar ten sessions after the last grid day


# ---------------------------------------------------------------------------
# Hours of fitting must not be lost, or mixed, by accident
# ---------------------------------------------------------------------------

def test_code_that_changes_during_the_download_pins_nothing(lab, monkeypatch, capsys):
    prints = iter(["at the start", "after a git pull"])
    monkeypatch.setattr(rs, "model_fingerprint", lambda: next(prints))
    assert lab.run("--forecasts") == rs.EXIT_FAILED
    assert "changed while" in capsys.readouterr().err and not lab.folder.manifest.exists()


def test_retry_failed_gives_a_broken_run_another_chance(lab, monkeypatch, capsys):
    with monkeypatch.context() as m:
        _spy_on_names(m, broken={NAMES[2]})
        assert lab.run("--forecasts") == rs.EXIT_UNFINISHED
        assert lab.run("--forecasts") == rs.EXIT_FAILED
    assert "--retry-failed" in capsys.readouterr().err
    done = _spy_on_names(monkeypatch)
    assert lab.run("--forecasts") == rs.EXIT_FAILED and done == []  # not by itself
    assert lab.run("--forecasts", "--retry-failed") == 0
    assert done == [NAMES[2]] and _failures(lab) == {}


@pytest.mark.parametrize("left_over", [json.dumps({NAMES[0]: {"tries": 1, "error": "x"}}), "", "[1]"])
def test_a_stale_or_damaged_failure_list_does_not_block_a_finished_run(lab, left_over):
    assert lab.run("--forecasts") == 0
    lab.folder.failed.write_text(left_over)
    assert lab.run("--forecasts") == 0
    assert _failures(lab) == {} and lab.run("--size-check") == 0


def test_a_finished_run_says_how_often_each_model_gave_nothing(lab, capsys):
    assert lab.run("--forecasts") == 0
    said = capsys.readouterr().err
    assert all(f"{m}: no output on 0 of " in said for m in ps.BASE_MODELS)


def test_a_model_silent_on_too_many_origins_overall_blocks_the_size_check(lab, monkeypatch, capsys):
    monkeypatch.setattr(rs, "check_output", lambda rows, symbol: None)

    class Quiet(Engine):
        def forecast_from_arima_fit(self, c, h):
            return float("nan") if float(c[-1] * 1e6) % 1 < 0.5 else super().forecast_from_arima_fit(c, h)

    monkeypatch.setattr(rs, "probe", lambda engine: None)
    assert lab.run("--forecasts", engine=Quiet()) == 0
    capsys.readouterr()
    assert lab.run("--size-check") == rs.EXIT_FAILED
    assert "arima gave no forecast" in capsys.readouterr().err and not lab.folder.size_check.exists()


def test_a_second_run_at_the_same_time_is_refused(lab, capsys):
    import fcntl

    lab.folder.root.mkdir(parents=True)
    with open(lab.folder.root / "f4.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert lab.run("--forecasts") == rs.EXIT_FAILED
    assert "another F4 run" in capsys.readouterr().err and lab.bars.calls == 0


def test_too_few_scored_days_refuse_the_read(lab, monkeypatch, capsys):
    assert lab.run("--forecasts") == 0 and lab.run("--size-check") == 0
    real = rs.add_outcomes

    def half_missing(rows, inputs):
        out = real(rows, inputs)
        out.loc[out["date"] < out["date"].median(), "price_30"] = np.nan
        return out

    monkeypatch.setattr(rs, "scoring_fingerprint", lambda: json.loads(lab.folder.size_check.read_text())[
        "scoring_fingerprint"])
    monkeypatch.setattr(rs, "add_outcomes", half_missing)
    assert lab.run("--read") != 0
    assert "refused" in capsys.readouterr().err and not lab.frozen.exists()


@pytest.mark.parametrize("feed", ["unreadable", "no payers"])
def test_a_broken_dividend_feed_pins_nothing(lab, feed):
    def broken(symbol, job=None):
        bad = [{"date": "2015-02-02", "dividend": "n/a"}] * 5
        return dividends(symbol) + bad if feed == "unreadable" else []

    assert lab.run("--forecasts", dividends_fetch=broken) == rs.EXIT_FAILED
    assert not lab.folder.manifest.exists()


def test_only_a_few_names_can_be_released(lab, capsys):
    gone = NAMES[1:9]

    def flaky(symbol, job=None):
        return None if symbol in gone else dividends(symbol)

    assert lab.run("--forecasts", "--release-failed", ",".join(gone), dividends_fetch=flaky) == rs.EXIT_FAILED
    assert "too many" in capsys.readouterr().err and not lab.folder.manifest.exists()


def test_a_refusal_by_the_bar_store_itself_exits_75(lab, monkeypatch):
    """The real store reports a refusal as ``BarsUnavailable``, not ``NotAdmitted``."""
    for refused, code in ((True, rs.EXIT_REFUSED), (False, rs.EXIT_FAILED)):
        def unavailable(*a, **k):
            raise rs.bt.BarsUnavailable("no bars", refused=refused)

        monkeypatch.setattr(rs.bt, "load_bars", unavailable)
        assert lab.run("--forecasts") == code
        assert not lab.folder.manifest.exists()


# ---------------------------------------------------------------------------
# What the fingerprints cover
# ---------------------------------------------------------------------------

def _commented(x):
    """A docstring."""
    # a comment
    return x + 1


def _reworded(x):
    """Another docstring, with other words."""

    return x + 1


def _changed(x):
    """A docstring."""
    return x + 2


def test_only_code_counts_not_comments_or_docstrings():
    one, two, three = (rs._code(f).split("\n", 1)[1] for f in (_commented, _reworded, _changed))
    assert one == two != three


@pytest.mark.parametrize("fingerprint, holder, name", [
    ("model_fingerprint", "engine", "run_prophet_forecast"), ("model_fingerprint", "engine", "run_arima_fit"),
    ("model_fingerprint", "ps", "forecast_origin"), ("model_fingerprint", "rs", "origins"),
    ("scoring_fingerprint", "rs", "add_outcomes"), ("scoring_fingerprint", "rs", "ten_day_moves"),
    ("scoring_fingerprint", "rs.lf", "price_log_return")])
def test_a_change_in_the_code_that_matters_changes_the_fingerprint(monkeypatch, fingerprint, holder, name):
    import forecasting_engine as fe

    target = {"engine": fe.ForecastingEngine, "ps": ps, "rs": rs, "rs.lf": rs.lf}[holder]
    before = getattr(rs, fingerprint)()
    assert getattr(rs, fingerprint)() == before
    monkeypatch.setattr(target, name, _changed)
    assert getattr(rs, fingerprint)() != before


@pytest.mark.parametrize("package", ["prophet", "cmdstanpy", "statsmodels", "numpy"])
def test_another_library_version_changes_the_model_fingerprint(monkeypatch, package):
    from importlib import metadata

    before, real = rs.model_fingerprint(), metadata.version
    monkeypatch.setattr(metadata, "version", lambda name: "99" if name == package else real(name))
    assert rs.model_fingerprint() != before


def test_stans_leftovers_are_removed_folders_too(tmp_path, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "cmdstanpy", SimpleNamespace(_TMPDIR=str(tmp_path / "stan")))
    (tmp_path / "stan" / "fit1").mkdir(parents=True)
    (tmp_path / "stan" / "fit1" / "draws.csv").write_text("x")
    (tmp_path / "stan" / "data.json").write_text("{}")
    (tmp_path / "keep.txt").write_text("not Stan's")
    rs.quiet_cmdstan()()
    assert list((tmp_path / "stan").iterdir()) == []
    assert (tmp_path / "keep.txt").exists()
